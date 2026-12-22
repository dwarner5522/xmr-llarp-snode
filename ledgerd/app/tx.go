package app

import (
	"bytes"
	"crypto/ed25519"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
)

// Transaction types (SNODE_WALLET_PLAN.md Section 3).
const (
	TxRegister      = "register"       // snode key signs the registration; operator reserve proof
	TxContribute    = "contribute"     // contributor reserve proof
	TxWithdraw      = "withdraw"       // contributor wallet signature
	TxDeregister    = "deregister"     // snode key, or operator wallet signature
	TxStakeSpent    = "stake_spent"    // evidence: a staked output was spent
	TxMoneroAnchor  = "monero_anchor"  // block proposer: a Monero block every validator can see
	TxValidatorJoin = "validator_join" // snode key: this snode runs a ledger node and will validate
	TxHealthVote    = "health_vote"    // later
	TxPaymentProof  = "payment_proof"  // anyone: a payer's Monero tx proofs that a payee snode's contributors were paid
	TxLeaseConfig   = "lease_config"   // snode key: its lease-signing key and lease gossip address (G2)
	TxPassClaim     = "pass_claim"     // gateway snode key: a Monero transaction paid for one session pass
)

// Tx is the envelope for every ledger transaction. Signer and Sig (the snode's LLARP
// router identity key, ed25519) are set on register and on a key-signed deregister;
// every other type is authorized by a Monero proof or wallet signature in its body.
type Tx struct {
	Type   string          `json:"type"`
	Body   json.RawMessage `json:"body"`
	Signer string          `json:"signer,omitempty"`
	Sig    string          `json:"sig,omitempty"`
}

// Registration is what `prepare-registration` signs on the server with the snode key.
// The operator's wallet adds its reserve proof to make the register transaction.
type Registration struct {
	SnodePubkey    string     `json:"snode_pubkey"`
	Operator       string     `json:"operator"`
	OperatorAmount uint64     `json:"operator_amount"`
	FeeBps         uint64     `json:"fee_bps"`
	Reserved       []Reserved `json:"reserved"`
	Expiry         int64      `json:"expiry"` // unix seconds
}

type RegisterBody struct {
	Registration json.RawMessage `json:"registration"`
	Proof        string          `json:"proof"`
}

type ContributeBody struct {
	SnodePubkey string `json:"snode_pubkey"`
	Address     string `json:"address"`
	Amount      uint64 `json:"amount"`
	Proof       string `json:"proof"`
}

type WithdrawBody struct {
	SnodePubkey string `json:"snode_pubkey"`
	Address     string `json:"address"`
	Nonce       uint64 `json:"nonce"`
	Signature   string `json:"signature"`
}

// DeregisterBody: either the envelope is signed by the snode key (Address and
// Signature empty), or Signature is the operator wallet's signature. Either way Nonce
// makes each deregistration unique, so an old one can't be replayed after the snode
// registers again.
type DeregisterBody struct {
	SnodePubkey string `json:"snode_pubkey"`
	Address     string `json:"address,omitempty"`
	Nonce       uint64 `json:"nonce,omitempty"`
	Signature   string `json:"signature,omitempty"`
}

type StakeSpentBody struct {
	KeyImage string `json:"key_image"`
	TxID     string `json:"txid"`
}

// ValidatorJoinBody: an active snode offers to validate. Its ledger node sends this
// itself once it's in sync (llarp-ledgerd serve -key).
//
// Epoch binds it to the ledger's current epoch: it's only valid in that epoch or the
// next. That makes every join a distinct transaction (CometBFT's mempool drops exact
// repeats) and stops anyone replaying an old join to pull an offline snode back into
// the committee.
type ValidatorJoinBody struct {
	SnodePubkey string `json:"snode_pubkey"`
	Epoch       int64  `json:"epoch"`
}

// PaymentProofBody: one Monero transaction paid a payee snode's contributors for an
// epoch. Outputs has one entry per contributor in that epoch's split, each with the
// amount received and a `get_tx_proof` signature over PaymentMessage. The payer's
// wallet can prove every output (it knows the tx key); TxHeight is the block the
// transaction is in, which validators check against their own node.
type PaymentProofBody struct {
	SnodePubkey string          `json:"snode_pubkey"`
	Epoch       int64           `json:"epoch"`
	TxID        string          `json:"txid"`
	TxHeight    uint64          `json:"tx_height"`
	Outputs     []PaymentOutput `json:"outputs"`
}

type PaymentOutput struct {
	Address string `json:"address"`
	Amount  uint64 `json:"amount"`
	Proof   string `json:"proof"`
}

// LeaseConfigBody sets a snode's lease-signing key and gossip address. Both are given
// in full every time (empty clears); Nonce must be larger than the last one applied,
// so an old configuration can't be replayed.
type LeaseConfigBody struct {
	SnodePubkey string `json:"snode_pubkey"`
	LeaseKey    string `json:"lease_key"`
	Gossip      string `json:"gossip"`
	Nonce       uint64 `json:"nonce"`
}

// PassClaimBody: the gateway SnodePubkey accepted Monero transaction TxID as payment for
// the session pass Session (sha256 of the client's secret). The gateway has checked the
// payment itself; the ledger's part is that a transaction pays for one session only.
type PassClaimBody struct {
	SnodePubkey string `json:"snode_pubkey"`
	TxID        string `json:"txid"`
	Session     string `json:"session"`
}

type AnchorBody struct {
	Height uint64 `json:"height"`
	Hash   string `json:"hash"`
}

// ---------------------------------------------------------------- messages

// The texts Monero proofs and signatures commit to. Each names the ledger, so nothing
// signed for one chain (or a testnet) is valid on another.

func StakeMessage(chainID, snode, address string) string {
	return fmt.Sprintf("llarp-monero/v0/%s/stake/%s/%s", chainID, snode, address)
}

func WithdrawMessage(chainID, snode, address string, nonce uint64) string {
	return fmt.Sprintf("llarp-monero/v0/%s/withdraw/%s/%s/%d", chainID, snode, address, nonce)
}

// PaymentMessage is what each output's transaction proof commits to.
func PaymentMessage(chainID, snode string, epoch int64) string {
	return fmt.Sprintf("llarp-monero/v0/%s/payment/%s/%d", chainID, snode, epoch)
}

func DeregisterMessage(chainID, snode string, nonce uint64) string {
	return fmt.Sprintf("llarp-monero/v0/%s/deregister/%s/%d", chainID, snode, nonce)
}

// ---------------------------------------------------------------- encoding

var hex32RE = regexp.MustCompile(`^[0-9a-f]{64}$`)

// canonical re-encodes JSON with sorted keys and no whitespace. Numbers are kept as
// written (UseNumber), so piconero amounts don't lose precision. Python's
// json.dumps(sort_keys=True, separators=(",", ":")) gives the same bytes for the ASCII
// values used here.
func canonical(body []byte) ([]byte, error) {
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.UseNumber()
	var v any
	if err := dec.Decode(&v); err != nil {
		return nil, err
	}
	if dec.More() {
		return nil, errors.New("trailing data")
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		return nil, err
	}
	return bytes.TrimRight(buf.Bytes(), "\n"), nil
}

// signingBytes binds a signature to one chain and one transaction type.
func signingBytes(chainID, typ string, body []byte) ([]byte, error) {
	c, err := canonical(body)
	if err != nil {
		return nil, err
	}
	return append([]byte(fmt.Sprintf("llarp-ledger/v0/%s/%s:", chainID, typ)), c...), nil
}

func sign(chainID, typ string, body []byte, priv ed25519.PrivateKey) (signer, sig string, err error) {
	msg, err := signingBytes(chainID, typ, body)
	if err != nil {
		return "", "", err
	}
	return hex.EncodeToString(priv.Public().(ed25519.PublicKey)), hex.EncodeToString(ed25519.Sign(priv, msg)), nil
}

func verifySig(chainID, typ string, body []byte, signer, sig string) error {
	pub, err := hex.DecodeString(signer)
	if err != nil || len(pub) != ed25519.PublicKeySize {
		return errors.New("bad signer key")
	}
	s, err := hex.DecodeString(sig)
	if err != nil || len(s) != ed25519.SignatureSize {
		return errors.New("bad signature encoding")
	}
	msg, err := signingBytes(chainID, typ, body)
	if err != nil {
		return fmt.Errorf("bad body: %w", err)
	}
	if !ed25519.Verify(pub, msg, s) {
		return errors.New("signature does not verify")
	}
	return nil
}

// Prepared is a registration signed by the snode key: `prepare-registration`'s output,
// which the operator's wallet turns into a register transaction.
type Prepared struct {
	Registration json.RawMessage `json:"registration"`
	Signer       string          `json:"signer"`
	Sig          string          `json:"sig"`
}

func PrepareRegistration(chainID string, reg Registration, priv ed25519.PrivateKey) (*Prepared, error) {
	raw, err := json.Marshal(reg)
	if err != nil {
		return nil, err
	}
	signer, sig, err := sign(chainID, TxRegister, raw, priv)
	if err != nil {
		return nil, err
	}
	return &Prepared{Registration: raw, Signer: signer, Sig: sig}, nil
}

// PreparedLinePrefix starts the one-line form of a prepared registration, the string an
// operator pastes into their wallet (like Oxen's "register_service_node ..." command).
const PreparedLinePrefix = "llarp-register:"

// Line is the prepared registration as one pasteable line.
func (p *Prepared) Line() (string, error) {
	b, err := json.Marshal(p)
	if err != nil {
		return "", err
	}
	return PreparedLinePrefix + base64.RawURLEncoding.EncodeToString(b), nil
}

// ParsePrepared reads either form: the one-line string or the JSON object.
func ParsePrepared(text string) (*Prepared, error) {
	text = strings.TrimSpace(text)
	raw := []byte(text)
	if strings.HasPrefix(text, PreparedLinePrefix) {
		var err error
		if raw, err = base64.RawURLEncoding.DecodeString(strings.TrimPrefix(text, PreparedLinePrefix)); err != nil {
			return nil, fmt.Errorf("prepared registration: %w", err)
		}
	}
	var p Prepared
	if err := strictUnmarshal(raw, &p); err != nil {
		return nil, fmt.Errorf("prepared registration: %w", err)
	}
	if len(p.Registration) == 0 || p.Signer == "" || p.Sig == "" {
		return nil, errors.New("prepared registration is incomplete")
	}
	return &p, nil
}

// RegisterTx adds the operator's reserve proof to a prepared registration.
func RegisterTx(p *Prepared, proof string) ([]byte, error) {
	body, err := json.Marshal(RegisterBody{Registration: p.Registration, Proof: proof})
	if err != nil {
		return nil, err
	}
	return json.Marshal(Tx{Type: TxRegister, Body: body, Signer: p.Signer, Sig: p.Sig})
}

// UnsignedTx wraps a body authorized by its own Monero proof or signature.
func UnsignedTx(typ string, body any) ([]byte, error) {
	raw, err := json.Marshal(body)
	if err != nil {
		return nil, err
	}
	return json.Marshal(Tx{Type: typ, Body: raw})
}

// KeySignedTx is a body signed by the snode key (deregister).
func KeySignedTx(chainID, typ string, body any, priv ed25519.PrivateKey) ([]byte, error) {
	raw, err := json.Marshal(body)
	if err != nil {
		return nil, err
	}
	signer, sig, err := sign(chainID, typ, raw, priv)
	if err != nil {
		return nil, err
	}
	return json.Marshal(Tx{Type: typ, Body: raw, Signer: signer, Sig: sig})
}

// ---------------------------------------------------------------- parsing

// Parsed is a transaction that passed every check needing neither ledger state nor a
// Monero node.
type Parsed struct {
	Tx         *Tx
	Reg        *Registration
	Register   *RegisterBody
	Contribute *ContributeBody
	Withdraw   *WithdrawBody
	Deregister *DeregisterBody
	StakeSpent *StakeSpentBody
	Anchor     *AnchorBody
	Join       *ValidatorJoinBody
	Payment    *PaymentProofBody
	LeaseCfg   *LeaseConfigBody
	PassClaim  *PassClaimBody
	Entries    []ReserveProofEntry // from the reserve proof, if any
}

// KeyImages of the reserve proof's outputs.
func (p *Parsed) KeyImages() []string {
	out := make([]string, len(p.Entries))
	for i, e := range p.Entries {
		out[i] = e.KeyImage
	}
	return out
}

func strictUnmarshal(b []byte, v any) error {
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil {
		return err
	}
	if dec.More() {
		return errors.New("trailing data")
	}
	return nil
}

func validPubkey(s string) bool { return hex32RE.MatchString(s) }

// Parse decodes a transaction and runs its stateless checks.
func Parse(chainID string, params Params, raw []byte) (*Parsed, error) {
	var tx Tx
	if err := strictUnmarshal(raw, &tx); err != nil {
		return nil, fmt.Errorf("bad envelope: %w", err)
	}
	p := &Parsed{Tx: &tx}
	var err error
	keySigned := false
	net := params.MoneroNetwork
	switch tx.Type {
	case TxRegister:
		var b RegisterBody
		if err := strictUnmarshal(tx.Body, &b); err != nil {
			return nil, err
		}
		var reg Registration
		if err := strictUnmarshal(b.Registration, &reg); err != nil {
			return nil, fmt.Errorf("registration: %w", err)
		}
		if err := verifySig(chainID, TxRegister, b.Registration, tx.Signer, tx.Sig); err != nil {
			return nil, fmt.Errorf("registration: %w", err)
		}
		if reg.SnodePubkey != tx.Signer {
			return nil, errors.New("a registration must be signed by the snode key it registers")
		}
		if err := ValidateAddress(reg.Operator, net); err != nil {
			return nil, fmt.Errorf("operator: %w", err)
		}
		if reg.FeeBps > 10000 {
			return nil, errors.New("fee_bps is at most 10000 (100 %)")
		}
		if reg.OperatorAmount < params.OperatorMin() {
			return nil, fmt.Errorf("the operator must stake at least %s XMR", xmr(params.OperatorMin()))
		}
		if reg.OperatorAmount > params.StakeRequired {
			return nil, fmt.Errorf("the operator stake can't exceed the %s XMR required", xmr(params.StakeRequired))
		}
		if 1+len(reg.Reserved) > params.MaxContributors {
			return nil, fmt.Errorf("at most %d contributors including the operator", params.MaxContributors)
		}
		sum := reg.OperatorAmount
		seen := map[string]bool{reg.Operator: true}
		for _, r := range reg.Reserved {
			if err := ValidateAddress(r.Address, net); err != nil {
				return nil, fmt.Errorf("reserved spot: %w", err)
			}
			if seen[r.Address] {
				return nil, errors.New("an address can hold only one spot")
			}
			seen[r.Address] = true
			if r.Amount == 0 {
				return nil, errors.New("a reserved spot needs an amount")
			}
			sum += r.Amount
		}
		if sum > params.StakeRequired {
			return nil, errors.New("operator stake plus reserved spots exceed the stake required")
		}
		p.Reg, p.Register = &reg, &b
		keySigned = true
		if p.Entries, err = DecodeReserveProof(b.Proof); err != nil {
			return nil, err
		}
	case TxContribute:
		var b ContributeBody
		if err := strictUnmarshal(tx.Body, &b); err != nil {
			return nil, err
		}
		if !validPubkey(b.SnodePubkey) {
			return nil, errors.New("snode_pubkey must be 32 bytes of lowercase hex")
		}
		if err := ValidateAddress(b.Address, net); err != nil {
			return nil, err
		}
		if b.Amount == 0 {
			return nil, errors.New("amount must be positive")
		}
		p.Contribute = &b
		if p.Entries, err = DecodeReserveProof(b.Proof); err != nil {
			return nil, err
		}
	case TxWithdraw:
		var b WithdrawBody
		if err := strictUnmarshal(tx.Body, &b); err != nil {
			return nil, err
		}
		if !validPubkey(b.SnodePubkey) {
			return nil, errors.New("snode_pubkey must be 32 bytes of lowercase hex")
		}
		if err := ValidateAddress(b.Address, net); err != nil {
			return nil, err
		}
		if !strings.HasPrefix(b.Signature, "SigV2") {
			return nil, errors.New("signature must be a wallet signature (SigV2...)")
		}
		p.Withdraw = &b
	case TxDeregister:
		var b DeregisterBody
		if err := strictUnmarshal(tx.Body, &b); err != nil {
			return nil, err
		}
		if !validPubkey(b.SnodePubkey) {
			return nil, errors.New("snode_pubkey must be 32 bytes of lowercase hex")
		}
		if b.Signature == "" {
			if err := verifySig(chainID, TxDeregister, tx.Body, tx.Signer, tx.Sig); err != nil {
				return nil, err
			}
			if tx.Signer != b.SnodePubkey {
				return nil, errors.New("deregister must be signed by the snode's own key or its operator's wallet")
			}
			if b.Nonce == 0 {
				return nil, errors.New("a deregister signed by the snode key needs a nonce")
			}
			keySigned = true
		} else {
			if err := ValidateAddress(b.Address, net); err != nil {
				return nil, err
			}
			if !strings.HasPrefix(b.Signature, "SigV2") {
				return nil, errors.New("signature must be a wallet signature (SigV2...)")
			}
		}
		p.Deregister = &b
	case TxStakeSpent:
		var b StakeSpentBody
		if err := strictUnmarshal(tx.Body, &b); err != nil {
			return nil, err
		}
		if !hex32RE.MatchString(b.KeyImage) || !hex32RE.MatchString(b.TxID) {
			return nil, errors.New("key_image and txid must be 32 bytes of lowercase hex")
		}
		p.StakeSpent = &b
	case TxMoneroAnchor:
		var b AnchorBody
		if err := strictUnmarshal(tx.Body, &b); err != nil {
			return nil, err
		}
		if !hex32RE.MatchString(b.Hash) || b.Height == 0 {
			return nil, errors.New("anchor needs a height and a 32-byte hex hash")
		}
		p.Anchor = &b
	case TxValidatorJoin:
		var b ValidatorJoinBody
		if err := strictUnmarshal(tx.Body, &b); err != nil {
			return nil, err
		}
		if err := verifySig(chainID, TxValidatorJoin, tx.Body, tx.Signer, tx.Sig); err != nil {
			return nil, err
		}
		if tx.Signer != b.SnodePubkey {
			return nil, errors.New("validator_join must be signed by the snode's own key")
		}
		keySigned = true
		p.Join = &b
	case TxPaymentProof:
		var b PaymentProofBody
		if err := strictUnmarshal(tx.Body, &b); err != nil {
			return nil, err
		}
		switch {
		case !validPubkey(b.SnodePubkey):
			return nil, errors.New("snode_pubkey must be 32 bytes of lowercase hex")
		case !hex32RE.MatchString(b.TxID):
			return nil, errors.New("txid must be 32 bytes of lowercase hex")
		case b.TxHeight == 0 || b.Epoch <= 0:
			return nil, errors.New("payment needs an epoch and the transaction's block height")
		case len(b.Outputs) == 0 || len(b.Outputs) > params.MaxContributors:
			return nil, fmt.Errorf("payment needs 1 to %d outputs", params.MaxContributors)
		}
		seen := map[string]bool{}
		for _, o := range b.Outputs {
			if err := ValidateAddress(o.Address, params.MoneroNetwork); err != nil {
				return nil, err
			}
			if seen[o.Address] {
				return nil, errors.New("each address may appear once")
			}
			seen[o.Address] = true
			if o.Amount == 0 {
				return nil, errors.New("output amounts must be positive")
			}
			if !strings.HasPrefix(o.Proof, "OutProofV2") && !strings.HasPrefix(o.Proof, "InProofV2") {
				return nil, errors.New("proofs must be Monero transaction proofs (OutProofV2/InProofV2)")
			}
		}
		p.Payment = &b
	case TxLeaseConfig:
		var b LeaseConfigBody
		if err := strictUnmarshal(tx.Body, &b); err != nil {
			return nil, err
		}
		if err := verifySig(chainID, TxLeaseConfig, tx.Body, tx.Signer, tx.Sig); err != nil {
			return nil, err
		}
		if tx.Signer != b.SnodePubkey {
			return nil, errors.New("lease_config must be signed by the snode's own key")
		}
		if b.Nonce == 0 {
			return nil, errors.New("lease_config needs a nonce")
		}
		if b.LeaseKey != "" {
			if _, err := ParseLeaseKey(b.LeaseKey); err != nil {
				return nil, err
			}
		}
		if b.Gossip != "" {
			if err := validGossip(b.Gossip); err != nil {
				return nil, err
			}
		}
		keySigned = true
		p.LeaseCfg = &b
	case TxPassClaim:
		var b PassClaimBody
		if err := strictUnmarshal(tx.Body, &b); err != nil {
			return nil, err
		}
		if err := verifySig(chainID, TxPassClaim, tx.Body, tx.Signer, tx.Sig); err != nil {
			return nil, err
		}
		if tx.Signer != b.SnodePubkey {
			return nil, errors.New("pass_claim must be signed by the snode's own key")
		}
		if !hex32RE.MatchString(b.TxID) || !hex32RE.MatchString(b.Session) {
			return nil, errors.New("txid and session must be 32 bytes of lowercase hex")
		}
		keySigned = true
		p.PassClaim = &b
	case TxHealthVote:
		return nil, errNotYet
	default:
		return nil, fmt.Errorf("unknown transaction type %q", tx.Type)
	}
	if !keySigned && (tx.Signer != "" || tx.Sig != "") {
		return nil, errors.New("this transaction type carries no key signature")
	}
	return p, nil
}

var errNotYet = errors.New("not implemented yet")

// xmr formats piconero for messages.
func xmr(atomic uint64) string {
	s := fmt.Sprintf("%d.%012d", atomic/Atomic, atomic%Atomic)
	s = strings.TrimRight(s, "0")
	return strings.TrimSuffix(s, ".")
}
