package app

import (
	"errors"
	"fmt"

	"github.com/dwarner5522/xmr-llarp-snode/ledgerd/monero"
)

// Monero is what a validator asks its own Monero node and wallet service. These are the
// ledger's "external facts": they are checked in CheckTx and ProcessProposal, never in
// FinalizeBlock, so applying a block stays deterministic. Validators whose nodes
// disagree simply vote against a proposal; it commits only with more than 2/3.
type Monero interface {
	Height() (uint64, error)
	BlockHash(height uint64) (string, error)
	Txs(hashes []string) (map[string]monero.TxInfo, error)
	BlockTxHashes(height uint64) ([]string, error)
	CheckReserveProof(address, message, signature string) (monero.ReserveCheck, error)
	VerifySignature(address, data, signature string) (bool, error)
	CheckTxProof(txid, address, message, signature string) (monero.TxProofCheck, error)
}

// Node joins a monerod and a monero-wallet-rpc into a Monero.
type Node struct {
	Daemon monero.Daemon
	Wallet monero.Wallet
}

func (n Node) Height() (uint64, error)                          { return n.Daemon.Height() }
func (n Node) BlockHash(h uint64) (string, error)               { return n.Daemon.BlockHash(h) }
func (n Node) Txs(h []string) (map[string]monero.TxInfo, error) { return n.Daemon.Txs(h) }
func (n Node) BlockTxHashes(h uint64) ([]string, error)         { return n.Daemon.BlockTxHashes(h) }
func (n Node) CheckReserveProof(a, m, s string) (monero.ReserveCheck, error) {
	return n.Wallet.CheckReserveProof(a, m, s)
}
func (n Node) VerifySignature(a, d, s string) (bool, error) { return n.Wallet.Verify(a, d, s) }
func (n Node) CheckTxProof(t, a, m, s string) (monero.TxProofCheck, error) {
	return n.Wallet.CheckTxProof(t, a, m, s)
}

var errNoMonero = errors.New("this validator has no Monero node configured")

// verifyExternal checks what only a Monero node can tell. It reads no ledger state.
func verifyExternal(m Monero, chainID string, params Params, p *Parsed) error {
	if m == nil {
		return errNoMonero
	}
	switch {
	case p.Reg != nil:
		return verifyStake(m, params, p.Entries, p.Reg.Operator, StakeMessage(chainID, p.Reg.SnodePubkey, p.Reg.Operator),
			p.Register.Proof, p.Reg.OperatorAmount)
	case p.Contribute != nil:
		b := p.Contribute
		return verifyStake(m, params, p.Entries, b.Address, StakeMessage(chainID, b.SnodePubkey, b.Address), b.Proof, b.Amount)
	case p.Withdraw != nil:
		b := p.Withdraw
		return verifyWalletSig(m, b.Address, WithdrawMessage(chainID, b.SnodePubkey, b.Address, b.Nonce), b.Signature)
	case p.Deregister != nil:
		b := p.Deregister
		if b.Signature == "" {
			return nil // signed by the snode key: nothing to ask Monero
		}
		return verifyWalletSig(m, b.Address, DeregisterMessage(chainID, b.SnodePubkey, b.Nonce), b.Signature)
	case p.StakeSpent != nil:
		b := p.StakeSpent
		txs, err := m.Txs([]string{b.TxID})
		if err != nil {
			return err
		}
		t := txs[b.TxID]
		if err := confirmed(m, params, t); err != nil {
			return err
		}
		for _, ki := range t.KeyImages {
			if ki == b.KeyImage {
				return nil
			}
		}
		return errors.New("that transaction doesn't spend that key image")
	case p.PassClaim != nil: // the gateway checks the payment: it is the one giving access
		return nil
	case p.LeaseCfg != nil: // the snode key's signature is all there is
		return nil
	case p.Join != nil:
		return nil // signed by the snode key: nothing to ask Monero
	case p.Payment != nil:
		b := p.Payment
		txs, err := m.Txs([]string{b.TxID})
		if err != nil {
			return err
		}
		t := txs[b.TxID]
		t.Hash = b.TxID
		if err := confirmed(m, params, t); err != nil {
			return err
		}
		if t.BlockHeight != b.TxHeight {
			return fmt.Errorf("transaction %s… is in block %d here, not %d", short(b.TxID), t.BlockHeight, b.TxHeight)
		}
		msg := PaymentMessage(chainID, b.SnodePubkey, b.Epoch)
		for _, o := range b.Outputs {
			r, err := m.CheckTxProof(b.TxID, o.Address, msg, o.Proof)
			if err != nil {
				return fmt.Errorf("tx proof: %w", err)
			}
			switch {
			case !r.Good:
				return fmt.Errorf("the tx proof for %s… doesn't verify for this transaction, snode and epoch", o.Address[:12])
			case r.Received != o.Amount:
				return fmt.Errorf("%s… received %s XMR in that transaction, not %s", o.Address[:12], xmr(r.Received), xmr(o.Amount))
			}
		}
		return nil
	case p.Anchor != nil:
		h, err := m.Height()
		if err != nil {
			return err
		}
		if p.Anchor.Height+params.Confirmations > h {
			return fmt.Errorf("anchor block %d is less than %d blocks deep here", p.Anchor.Height, params.Confirmations)
		}
		hash, err := m.BlockHash(p.Anchor.Height)
		if err != nil {
			return err
		}
		if hash != p.Anchor.Hash {
			return fmt.Errorf("anchor block %d is %s here, not %s", p.Anchor.Height, hash, p.Anchor.Hash)
		}
		return nil
	}
	return errors.New("nothing to verify")
}

// confirmed requires a transaction in the chain at least params.Confirmations deep.
func confirmed(m Monero, params Params, t monero.TxInfo) error {
	switch {
	case !t.Found:
		return fmt.Errorf("transaction %s… not found", short(t.Hash))
	case t.InPool:
		return fmt.Errorf("transaction %s… is still in the mempool", short(t.Hash))
	}
	h, err := m.Height()
	if err != nil {
		return err
	}
	if t.BlockHeight+params.Confirmations > h {
		return fmt.Errorf("transaction %s… has %d of %d confirmations", short(t.Hash), h-t.BlockHeight, params.Confirmations)
	}
	return nil
}

// verifyStake checks a reserve proof: valid for this address and message, nothing in
// it spent, at least amount in total, and every output confirmed deeply enough that a
// reorg won't undo it.
func verifyStake(m Monero, params Params, entries []ReserveProofEntry, address, message, proof string, amount uint64) error {
	res, err := m.CheckReserveProof(address, message, proof)
	if err != nil {
		return fmt.Errorf("reserve proof: %w", err)
	}
	switch {
	case !res.Good:
		return errors.New("reserve proof doesn't verify for this address, snode and ledger")
	case res.Spent > 0:
		return fmt.Errorf("reserve proof includes %s XMR already spent", xmr(res.Spent))
	case res.Total < amount:
		return fmt.Errorf("reserve proof covers %s XMR, less than the %s XMR staked", xmr(res.Total), xmr(amount))
	}
	hashes := make([]string, 0, len(entries))
	seen := map[string]bool{}
	for _, e := range entries {
		if !seen[e.TxID] {
			seen[e.TxID] = true
			hashes = append(hashes, e.TxID)
		}
	}
	txs, err := m.Txs(hashes)
	if err != nil {
		return err
	}
	for _, h := range hashes {
		t := txs[h]
		t.Hash = h
		if err := confirmed(m, params, t); err != nil {
			return err
		}
	}
	return nil
}

func verifyWalletSig(m Monero, address, message, sig string) error {
	ok, err := m.VerifySignature(address, message, sig)
	if err != nil {
		return fmt.Errorf("wallet signature: %w", err)
	}
	if !ok {
		return errors.New("wallet signature doesn't verify for this address")
	}
	return nil
}

func short(h string) string {
	if len(h) > 12 {
		return h[:12]
	}
	return h
}
