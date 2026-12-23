// Package app is llarp-ledgerd's CometBFT ABCI application for LLARP_Monero
// (SNODE_WALLET_PLAN.md Sections 2-3): snode registration and reserve-proof staking,
// and the round-robin payee schedule. It holds no funds.
//
// State is held in memory and saved to disk now and then (persist.go). Info reports the
// height it has, so on a restart CometBFT replays only the blocks after it. Replay re-runs
// FinalizeBlock only, which never asks Monero anything, so a restart doesn't depend on the
// Monero node.
package app

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"sync"
	"time"

	abcitypes "github.com/cometbft/cometbft/abci/types"
	cmtlog "github.com/cometbft/cometbft/libs/log"
	cmtproto "github.com/cometbft/cometbft/proto/tendermint/types"
)

const (
	CodeOK uint32 = iota
	CodeBadTx
	CodeRejected
	CodeNotYet   // a known transaction type whose milestone hasn't landed
	CodeExternal // the Monero check failed (or the node couldn't be asked)
)

type App struct {
	abcitypes.BaseApplication

	mu        sync.Mutex // CometBFT calls in from its consensus, mempool and query connections
	logger    cmtlog.Logger
	monero    Monero // this validator's own Monero node; nil: can't check stakes
	chainID   string
	committed *State
	working   *State // FinalizeBlock's result, swapped in by Commit
	watcher   *SpendWatcher
	contacts  ContactBook // how to reach the snodes; not ledger state

	statePath   string // where the committed state is saved; empty: nowhere
	saveEvery   time.Duration
	lastSave    time.Time
	savedHeight int64
}

func New(logger cmtlog.Logger, m Monero) *App {
	a := &App{logger: logger, monero: m, committed: NewState(DefaultParams)}
	if m != nil {
		a.watcher = NewSpendWatcher(m, func() map[string]uint64 {
			a.mu.Lock()
			defer a.mu.Unlock()
			return a.committed.StakedKeyImages()
		})
	}
	return a
}

// StartWatcher follows the Monero chain for spends of staked outputs (M4).
func (a *App) StartWatcher(ctx context.Context, interval time.Duration) {
	if a.watcher != nil {
		go a.watcher.Run(ctx, interval, func(f string, v ...any) { a.logger.Error(fmt.Sprintf(f, v...)) })
	}
}

// Committed returns a copy of the committed state (for the node's own helpers).
func (a *App) Committed() *State {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.committed.Clone()
}

func (a *App) ChainID() string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.chainID
}

func (a *App) Info(context.Context, *abcitypes.RequestInfo) (*abcitypes.ResponseInfo, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	res := &abcitypes.ResponseInfo{Data: "llarp-ledgerd (monero)", Version: "0.1.0"}
	if a.committed.Height > 0 { // at 0 CometBFT starts from genesis (InitChain)
		res.LastBlockHeight, res.LastBlockAppHash = a.committed.Height, a.committed.Hash()
	}
	return res, nil
}

func (a *App) InitChain(_ context.Context, req *abcitypes.RequestInitChain) (*abcitypes.ResponseInitChain, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	// genesis params override the defaults field by field, so a genesis written before
	// a parameter existed still gets its default
	params := DefaultParams
	if len(req.AppStateBytes) > 0 {
		var gen struct {
			Params json.RawMessage `json:"params"`
		}
		if err := json.Unmarshal(req.AppStateBytes, &gen); err != nil {
			return nil, fmt.Errorf("bad genesis app_state: %w", err)
		}
		if len(gen.Params) > 0 {
			if err := json.Unmarshal(gen.Params, &params); err != nil {
				return nil, fmt.Errorf("bad genesis params: %w", err)
			}
		}
	}
	if err := params.Validate(); err != nil {
		return nil, err
	}
	a.chainID = req.ChainId
	a.savedHeight = 0
	a.committed = NewState(params)
	a.committed.Time = req.Time.Unix()
	for _, v := range req.Validators {
		pk := v.PubKey.GetEd25519()
		if len(pk) != 32 {
			return nil, errors.New("genesis validators must use ed25519 keys")
		}
		a.committed.Genesis[hex.EncodeToString(pk)] = v.Power
		a.committed.Validators[hex.EncodeToString(pk)] = v.Power
	}
	return &abcitypes.ResponseInitChain{AppHash: a.committed.Hash()}, nil
}

// check is everything short of changing committed state: parse, ask Monero (unless
// external is false), and apply to a scratch copy of st.
func (a *App) check(st *State, raw []byte, external bool) (uint32, string) {
	p, err := Parse(a.chainID, st.Params, raw)
	if errors.Is(err, errNotYet) {
		return CodeNotYet, err.Error()
	}
	if err != nil {
		return CodeBadTx, err.Error()
	}
	if !external {
		return apply(st, p)
	}
	// state checks first, on a trial copy, so a transaction the ledger would refuse
	// anyway doesn't cost a Monero round trip; st only changes if both pass
	trial := st.Clone()
	code, log := apply(trial, p)
	if code != CodeOK {
		return code, log
	}
	if err := verifyExternal(a.monero, a.chainID, st.Params, p); err != nil {
		return CodeExternal, err.Error()
	}
	*st = *trial
	return code, log
}

func (a *App) CheckTx(_ context.Context, req *abcitypes.RequestCheckTx) (*abcitypes.ResponseCheckTx, error) {
	// The lock only covers copying the committed state: the Monero round trip a new
	// transaction needs happens outside it, so a slow Monero node can't hold up the
	// consensus connection (FinalizeBlock, Commit) while a transaction is checked.
	a.mu.Lock()
	st := a.committed.Clone()
	a.mu.Unlock()
	// rechecks after each block only re-run the cheap state checks
	code, log := a.check(st, req.Tx, req.Type == abcitypes.CheckTxType_New)
	return &abcitypes.ResponseCheckTx{Code: code, Log: log}, nil
}

// PrepareProposal (this validator proposes): keep the transactions that pass every
// check, in order, and add a Monero anchor at each epoch boundary.
func (a *App) PrepareProposal(_ context.Context, req *abcitypes.RequestPrepareProposal) (*abcitypes.ResponsePrepareProposal, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	st := a.committed.Clone()
	var txs [][]byte
	var size int64
	add := func(raw []byte) {
		if size+int64(len(raw)) > req.MaxTxBytes {
			return
		}
		if code, log := a.check(st, raw, true); code != CodeOK {
			a.logger.Info("leaving a transaction out of the proposal", "code", code, "log", log)
			return
		}
		txs = append(txs, raw)
		size += int64(len(raw))
	}
	for _, raw := range req.Txs {
		add(raw)
	}
	if req.Height%st.Params.EpochBlocks == 0 && a.monero != nil {
		if raw, err := a.anchorTx(st); err == nil && raw != nil {
			add(raw)
		} else if err != nil {
			a.logger.Error("no Monero anchor this epoch", "err", err)
		}
	}
	// spends of staked outputs this node's watcher saw: the evidence is checked like any
	// transaction, so one only gets in once its spend is deep enough
	if a.watcher != nil {
		for _, b := range a.watcher.Found(func(ki string) bool { _, ok := st.KeyImages[ki]; return ok }) {
			if raw, err := UnsignedTx(TxStakeSpent, b); err == nil {
				add(raw)
			}
		}
	}
	return &abcitypes.ResponsePrepareProposal{Txs: txs}, nil
}

func (a *App) anchorTx(st *State) ([]byte, error) {
	h, err := a.monero.Height()
	if err != nil {
		return nil, err
	}
	if h <= st.Params.Confirmations {
		return nil, nil
	}
	at := h - st.Params.Confirmations
	if at <= st.Anchor.Height {
		return nil, nil
	}
	hash, err := a.monero.BlockHash(at)
	if err != nil {
		return nil, err
	}
	return UnsignedTx(TxMoneroAnchor, AnchorBody{Height: at, Hash: hash})
}

// ProcessProposal (every validator): accept the block only if every transaction passes
// against this validator's own Monero node.
func (a *App) ProcessProposal(_ context.Context, req *abcitypes.RequestProcessProposal) (*abcitypes.ResponseProcessProposal, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	st := a.committed.Clone()
	for _, raw := range req.Txs {
		if code, log := a.check(st, raw, true); code != CodeOK {
			a.logger.Info("rejecting proposal", "height", req.Height, "code", code, "log", log)
			return &abcitypes.ResponseProcessProposal{Status: abcitypes.ResponseProcessProposal_REJECT}, nil
		}
	}
	return &abcitypes.ResponseProcessProposal{Status: abcitypes.ResponseProcessProposal_ACCEPT}, nil
}

func (a *App) FinalizeBlock(_ context.Context, req *abcitypes.RequestFinalizeBlock) (*abcitypes.ResponseFinalizeBlock, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	st := a.committed.Clone()
	st.Height = req.Height
	st.Time = req.Time.Unix()
	results := make([]*abcitypes.ExecTxResult, len(req.Txs))
	for i, raw := range req.Txs {
		code, log := a.check(st, raw, false) // deterministic: no Monero calls here
		results[i] = &abcitypes.ExecTxResult{Code: code, Log: log}
	}
	// who signed the previous block (deterministic: it's part of this block)
	addrs := map[string]string{}
	for pk := range st.Validators {
		addrs[ValidatorAddress(pk)] = pk
	}
	var signers []string
	for _, v := range req.DecidedLastCommit.Votes {
		if v.BlockIdFlag == cmtproto.BlockIDFlagCommit {
			if pk, ok := addrs[strings.ToUpper(hex.EncodeToString(v.Validator.Address))]; ok {
				signers = append(signers, pk)
			}
		}
	}
	if req.Height > 1 {
		st.recordVotes(signers)
	}
	var updates []abcitypes.ValidatorUpdate
	if req.Height%st.Params.EpochBlocks == 0 {
		st.Epoch++
		st.pruneCooldown()
		st.Payees = st.nextPayees()
		st.schedulePayees()
		if jailed := st.jailAbsent(); len(jailed) > 0 {
			a.logger.Info("validators dropped for missing blocks", "snodes", strings.Join(jailed, ","))
		}
		updates = st.updateCommittee()
		a.logger.Info("new epoch", "epoch", st.Epoch, "payees", len(st.Payees), "validators", len(st.Validators))
	}
	a.working = st
	return &abcitypes.ResponseFinalizeBlock{TxResults: results, AppHash: st.Hash(), ValidatorUpdates: updates}, nil
}

func (a *App) Commit(context.Context, *abcitypes.RequestCommit) (*abcitypes.ResponseCommit, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.working != nil {
		a.committed, a.working = a.working, nil
		if time.Since(a.lastSave) >= a.saveEvery {
			if err := a.save(); err != nil { // not fatal: a restart just replays more
				a.logger.Error("couldn't save the state", "file", a.statePath, "err", err)
			}
		}
	}
	return &abcitypes.ResponseCommit{}, nil
}

// SnodeView is a snode as clients see it: the record plus its stake summary and
// payout split.
type SnodeView struct {
	*Snode
	Total      uint64  `json:"total"`
	Required   uint64  `json:"required"`
	OpenSpots  int     `json:"open_spots"`
	MinContrib uint64  `json:"min_contribution"`
	Split      []Share `json:"split"`
}

func view(st *State, sn *Snode) SnodeView {
	v := SnodeView{Snode: sn, Total: sn.Total(), Required: st.Params.StakeRequired, Split: sn.Split()}
	spots, rsum := sn.unfilledReserved()
	open := st.Params.MaxContributors - len(sn.Contributions) - len(spots)
	if open > 0 && v.Total+rsum < v.Required {
		v.OpenSpots = open
		v.MinContrib = ceilDiv(v.Required-v.Total-rsum, uint64(open))
	}
	return v
}

// Query paths: /state, /params, /snodes, /snode/<pubkey>, /payees, /schedule, /payments,
// /rewards/<address>, /validators, /keyimage/<hex>, /leases,
// /pass/<txid>, /contacts, /contacts/exchange.
func (a *App) Query(_ context.Context, req *abcitypes.RequestQuery) (*abcitypes.ResponseQuery, error) {
	if req.Path == "/contacts" || req.Path == "/contacts/exchange" { // not ledger state: takes the lock itself
		b, err := a.queryContacts(req.Path, req.Data)
		if err != nil {
			return &abcitypes.ResponseQuery{Code: CodeBadTx, Log: err.Error()}, nil
		}
		return &abcitypes.ResponseQuery{Code: CodeOK, Value: b}, nil
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	st := a.committed
	var v any
	switch {
	case req.Path == "/state":
		v = st
	case req.Path == "/params":
		v = map[string]any{"chain_id": a.chainID, "params": st.Params, "operator_min": st.Params.OperatorMin()}
	case req.Path == "/snodes":
		list := make([]SnodeView, 0, len(st.Snodes))
		for _, sn := range st.Snodes {
			list = append(list, view(st, sn))
		}
		sort.Slice(list, func(i, j int) bool { return list[i].Pubkey < list[j].Pubkey })
		v = list
	case strings.HasPrefix(req.Path, "/snode/"):
		sn, ok := st.Snodes[strings.TrimPrefix(req.Path, "/snode/")]
		if !ok {
			return &abcitypes.ResponseQuery{Code: CodeRejected, Log: "unknown snode", Height: st.Height}, nil
		}
		v = view(st, sn)
	case req.Path == "/payees":
		// this epoch's payees, with the split frozen when the epoch began
		payees := []ScheduledPayee{}
		if pe := st.scheduled(st.Epoch); pe != nil {
			payees = pe.Payees
		}
		v = map[string]any{"epoch": st.Epoch, "payees": payees}
	case req.Path == "/schedule":
		v = map[string]any{"epoch": st.Epoch, "window": st.Params.PaymentWindowEpochs, "schedule": st.Schedule}
	case req.Path == "/payments":
		v = st.Payments
	case strings.HasPrefix(req.Path, "/rewards/"):
		// what one address has received: its total, and its recent payments
		addr := strings.TrimPrefix(req.Path, "/rewards/")
		recent := []map[string]any{}
		for i := len(st.Payments) - 1; i >= 0; i-- {
			p := st.Payments[i]
			for _, o := range p.Outputs {
				if o.Address == addr {
					recent = append(recent, map[string]any{"epoch": p.Epoch, "snode": p.Snode, "txid": p.TxID,
						"tx_height": p.TxHeight, "height": p.Height, "amount": o.Amount})
				}
			}
		}
		v = map[string]any{"address": addr, "total": st.Rewards[addr], "recent": recent}
	case req.Path == "/validators":
		list := []map[string]any{}
		for pk, power := range st.Validators {
			_, genesis := st.Genesis[pk]
			_, snode := st.Snodes[pk]
			list = append(list, map[string]any{"pubkey": pk, "address": ValidatorAddress(pk), "power": power,
				"genesis": genesis, "snode": snode, "signed_this_epoch": st.Signed[pk]})
		}
		sort.Slice(list, func(i, j int) bool { return list[i]["pubkey"].(string) < list[j]["pubkey"].(string) })
		v = map[string]any{"epoch": st.Epoch, "blocks_this_epoch": st.EpochBlocks, "validators": list}
	case req.Path == "/leases":
		// what routers and clients need to check leases: the parameters, and every
		// active snode's lease key and gossip address
		list := []map[string]any{}
		for _, sn := range st.Snodes {
			if sn.Status == StatusActive {
				list = append(list, map[string]any{"snode": sn.Pubkey, "lease_key": sn.LeaseKey, "gossip": sn.Gossip})
			}
		}
		sort.Slice(list, func(i, j int) bool { return list[i]["snode"].(string) < list[j]["snode"].(string) })
		v = map[string]any{"chain_id": a.chainID, "min_hashrate": st.Params.MinHashrate, "lease_seconds": st.Params.LeaseSeconds,
			"pseudo_share_seconds": st.Params.PseudoShareSeconds, "pass_price": st.Params.PassCost(), "snodes": list}
	case strings.HasPrefix(req.Path, "/pass/"):
		c, ok := st.Passes[strings.TrimPrefix(req.Path, "/pass/")]
		if !ok {
			return &abcitypes.ResponseQuery{Code: CodeRejected, Log: "no pass was claimed with that transaction", Height: st.Height}, nil
		}
		v = c
	case strings.HasPrefix(req.Path, "/keyimage/"):
		ki := strings.TrimPrefix(req.Path, "/keyimage/")
		v = map[string]any{"snode": st.KeyImages[ki], "cooldown_until": st.Cooldown[ki]}
	default:
		return &abcitypes.ResponseQuery{Code: CodeBadTx, Log: "unknown path " + req.Path, Height: st.Height}, nil
	}
	b, err := json.Marshal(v)
	if err != nil {
		return nil, err
	}
	return &abcitypes.ResponseQuery{Code: CodeOK, Value: b, Height: st.Height}, nil
}

// apply checks p against st and, if valid, changes st. Deterministic: it reads only st
// and p, never Monero.
func apply(st *State, p *Parsed) (uint32, string) {
	switch {
	case p.Reg != nil:
		r := p.Reg
		if _, ok := st.Snodes[r.SnodePubkey]; ok {
			return CodeRejected, "this snode is already registered"
		}
		if r.Expiry <= st.Time {
			return CodeRejected, "this registration has expired; prepare a new one"
		}
		if r.Expiry > st.Time+st.Params.MaxExpirySeconds {
			return CodeRejected, "registration expiry is too far ahead"
		}
		if code, log := stakeUsable(st, p.Register.Proof, p.KeyImages()); code != CodeOK {
			return code, log
		}
		sn := &Snode{
			Pubkey: r.SnodePubkey, Operator: r.Operator, FeeBps: r.FeeBps, Reserved: r.Reserved,
			Contributions: []Contribution{}, Status: StatusPending, RegisteredHeight: st.Height, LastPaidEpoch: -1,
		}
		if sn.Reserved == nil {
			sn.Reserved = []Reserved{}
		}
		st.Snodes[sn.Pubkey] = sn
		st.Used[usedKey(p.Register.Proof)] = true
		st.addContribution(sn, Contribution{Address: r.Operator, Amount: r.OperatorAmount, KeyImages: p.KeyImages(), Height: st.Height, AnchorHeight: st.Anchor.Height})
		st.updateStatus(sn)
		return CodeOK, sn.Status

	case p.Contribute != nil:
		b := p.Contribute
		sn, ok := st.Snodes[b.SnodePubkey]
		if !ok {
			return CodeRejected, "unknown snode"
		}
		if sn.contributor(b.Address) >= 0 {
			return CodeRejected, "this address already contributes to this snode; withdraw first to change it"
		}
		if len(sn.Contributions) >= st.Params.MaxContributors {
			return CodeRejected, "this snode has no contributor spots left"
		}
		total := sn.Total()
		if total >= st.Params.StakeRequired {
			return CodeRejected, "this snode is fully staked"
		}
		remaining := st.Params.StakeRequired - total
		var counted uint64
		spots, rsum := sn.unfilledReserved()
		reserved := -1
		for i, r := range spots {
			if r.Address == b.Address {
				reserved = i
			}
		}
		if reserved >= 0 {
			if b.Amount < spots[reserved].Amount {
				return CodeRejected, fmt.Sprintf("this reserved spot needs at least %s XMR", xmr(spots[reserved].Amount))
			}
			counted = min(b.Amount, remaining)
		} else {
			open := st.Params.MaxContributors - len(sn.Contributions) - len(spots)
			if open <= 0 {
				return CodeRejected, "the remaining spots are reserved"
			}
			if remaining <= rsum {
				return CodeRejected, "the rest of the stake is reserved"
			}
			free := remaining - rsum
			least := ceilDiv(free, uint64(open))
			if b.Amount < least {
				return CodeRejected, fmt.Sprintf("the minimum contribution is %s XMR (%s XMR left over %d open spots)",
					xmr(least), xmr(free), open)
			}
			counted = min(b.Amount, free)
		}
		if code, log := stakeUsable(st, b.Proof, p.KeyImages()); code != CodeOK {
			return code, log
		}
		st.Used[usedKey(b.Proof)] = true
		st.addContribution(sn, Contribution{Address: b.Address, Amount: counted, KeyImages: p.KeyImages(), Height: st.Height, AnchorHeight: st.Anchor.Height})
		st.updateStatus(sn)
		return CodeOK, fmt.Sprintf("%s XMR counted; snode %s", xmr(counted), sn.Status)

	case p.Withdraw != nil:
		b := p.Withdraw
		sn, ok := st.Snodes[b.SnodePubkey]
		if !ok {
			return CodeRejected, "unknown snode"
		}
		i := sn.contributor(b.Address)
		switch {
		case i < 0:
			return CodeRejected, "this address doesn't contribute to this snode"
		case i == 0:
			return CodeRejected, "the operator can't withdraw alone; deregister the snode instead"
		case st.Used[usedKey(b.Signature)]:
			return CodeRejected, "this signature was already used"
		}
		st.Used[usedKey(b.Signature)] = true
		st.removeContribution(sn, i, true)
		st.updateStatus(sn)
		return CodeOK, "withdrawn; snode " + sn.Status

	case p.Deregister != nil:
		b := p.Deregister
		sn, ok := st.Snodes[b.SnodePubkey]
		if !ok {
			return CodeRejected, "unknown snode"
		}
		if b.Signature != "" {
			if b.Address != sn.Operator {
				return CodeRejected, "only the operator's wallet can deregister this snode"
			}
			if st.Used[usedKey(b.Signature)] {
				return CodeRejected, "this signature was already used"
			}
			st.Used[usedKey(b.Signature)] = true
		} else {
			// signed by the snode key: ed25519 signs deterministically, so the nonce in the
			// body makes each signature unique, and a used one is refused
			if st.Used[usedKey(p.Tx.Sig)] {
				return CodeRejected, "this signature was already used"
			}
			st.Used[usedKey(p.Tx.Sig)] = true
		}
		st.deregister(sn, true)
		return CodeOK, "deregistered"

	case p.StakeSpent != nil:
		ki := p.StakeSpent.KeyImage
		pk, ok := st.KeyImages[ki]
		if !ok {
			return CodeRejected, "that key image doesn't back any stake"
		}
		sn := st.Snodes[pk]
		for i, c := range sn.Contributions {
			for _, k := range c.KeyImages {
				if k != ki {
					continue
				}
				if i == 0 { // the operator's stake is gone: the snode is too
					st.deregister(sn, false)
					return CodeOK, "operator stake spent; snode deregistered"
				}
				st.removeContribution(sn, i, false)
				st.updateStatus(sn)
				return CodeOK, "contribution ended; snode " + sn.Status
			}
		}
		return CodeRejected, "inconsistent key image index" // unreachable

	case p.Join != nil:
		sn, ok := st.Snodes[p.Join.SnodePubkey]
		switch {
		case !ok:
			return CodeRejected, "unknown snode"
		case sn.Status != StatusActive:
			return CodeRejected, "only active (fully staked) snodes validate"
		case sn.Validator:
			return CodeRejected, "already joined"
		case p.Join.Epoch != st.Epoch && p.Join.Epoch != st.Epoch-1:
			return CodeRejected, fmt.Sprintf("this join is for epoch %d; the ledger is in epoch %d", p.Join.Epoch, st.Epoch)
		}
		sn.Validator = true
		return CodeOK, "joined; validates from the next epoch"

	case p.Payment != nil:
		b := p.Payment
		pe := st.scheduled(b.Epoch)
		if pe == nil {
			return CodeRejected, fmt.Sprintf("epoch %d isn't open for payments (the ledger is in epoch %d; payments are accepted for %d epochs)",
				b.Epoch, st.Epoch, st.Params.PaymentWindowEpochs)
		}
		var payee *ScheduledPayee
		for i := range pe.Payees {
			if pe.Payees[i].Snode == b.SnodePubkey {
				payee = &pe.Payees[i]
			}
		}
		if payee == nil {
			return CodeRejected, fmt.Sprintf("that snode isn't a payee in epoch %d", b.Epoch)
		}
		if b.TxHeight < pe.AnchorHeight {
			return CodeRejected, fmt.Sprintf("the transaction (Monero block %d) is older than epoch %d's schedule (block %d)", b.TxHeight, b.Epoch, pe.AnchorHeight)
		}
		outs := make([]PaidOutput, len(b.Outputs))
		for i, o := range b.Outputs {
			if st.Used[paymentKey(b.TxID, o.Address)] {
				return CodeRejected, fmt.Sprintf("the output to %s… in that transaction was already claimed", o.Address[:12])
			}
			outs[i] = PaidOutput{Address: o.Address, Amount: o.Amount}
		}
		credit, err := Credit(payee.Split, outs)
		if err != nil {
			return CodeRejected, err.Error()
		}
		pay := Payment{Epoch: b.Epoch, Snode: b.SnodePubkey, TxID: b.TxID, TxHeight: b.TxHeight, Height: st.Height, Credited: credit, Outputs: outs}
		for _, o := range outs {
			st.Used[paymentKey(b.TxID, o.Address)] = true
			st.Rewards[o.Address] += o.Amount
		}
		payee.Paid += credit
		st.Payments = append(st.Payments, pay)
		if n := len(st.Payments) - MaxPayments; n > 0 {
			st.Payments = append([]Payment{}, st.Payments[n:]...)
		}
		return CodeOK, fmt.Sprintf("credited %s XMR to the snode's epoch %d payout", xmr(credit), b.Epoch)

	case p.LeaseCfg != nil:
		b := p.LeaseCfg
		sn, ok := st.Snodes[b.SnodePubkey]
		switch {
		case !ok:
			return CodeRejected, "unknown snode"
		case b.Nonce <= sn.LeaseNonce:
			return CodeRejected, "an equal or newer lease_config was already applied"
		}
		if b.LeaseKey != "" {
			for pk, other := range st.Snodes {
				if pk != sn.Pubkey && other.LeaseKey == b.LeaseKey {
					return CodeRejected, "another snode already uses that lease key"
				}
			}
		}
		sn.LeaseKey, sn.Gossip, sn.LeaseNonce = b.LeaseKey, b.Gossip, b.Nonce
		return CodeOK, "lease configuration set"

	case p.PassClaim != nil:
		b := p.PassClaim
		sn, ok := st.Snodes[b.SnodePubkey]
		switch {
		case !ok || sn.Status != StatusActive:
			return CodeRejected, "only active snodes give session passes"
		case sn.LeaseKey == "":
			return CodeRejected, "this snode has no lease key, so it can't give access"
		}
		if _, used := st.Passes[b.TxID]; used {
			return CodeRejected, "that transaction already paid for a session pass"
		}
		if st.Passes == nil {
			st.Passes = map[string]PassClaim{}
		}
		st.Passes[b.TxID] = PassClaim{Session: b.Session, Gateway: b.SnodePubkey, Height: st.Height}
		return CodeOK, "session pass claimed"

	case p.Anchor != nil:
		if p.Anchor.Height <= st.Anchor.Height {
			return CodeRejected, "anchor is not newer than the last one"
		}
		st.Anchor = Anchor{Height: p.Anchor.Height, Hash: p.Anchor.Hash}
		return CodeOK, ""
	}
	return CodeBadTx, "empty transaction"
}

// stakeUsable: the proof is new and its outputs back nothing else.
func stakeUsable(st *State, proof string, kis []string) (uint32, string) {
	if st.Used[usedKey(proof)] {
		return CodeRejected, "this reserve proof was already used; make a new one"
	}
	if err := st.keyImagesFree(kis); err != nil {
		return CodeRejected, err.Error()
	}
	return CodeOK, ""
}
