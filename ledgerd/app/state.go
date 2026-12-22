package app

import (
	"crypto/sha256"

	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	abcitypes "github.com/cometbft/cometbft/abci/types"
	"math/big"
	"math/bits"
	"sort"
	"strings"
)

// Snode states (SNODE_WALLET_PLAN.md Section 3).
const (
	StatusPending = "pending" // registered, stake not complete
	StatusActive  = "active"  // fully staked: in the payee queue
)

const Atomic = 1_000_000_000_000 // piconero per XMR

// Params come from the genesis app_state and never change in v0.
type Params struct {
	EpochBlocks    int64  `json:"epoch_blocks"`
	PayeesPerEpoch int    `json:"payees_per_epoch"`
	MoneroNetwork  string `json:"monero_network"` // mainnet | stagenet | testnet (regtest uses mainnet)
	StakeRequired  uint64 `json:"stake_required"` // piconero
	OperatorMinBps uint64 `json:"operator_min_bps"`
	// operator included; one payout tx pays every contributor plus change, within
	// Monero's 16-output limit
	MaxContributors int    `json:"max_contributors"`
	Confirmations   uint64 `json:"confirmations"`
	// epochs a withdrawn or deregistered stake's key images stay reserved
	CooldownEpochs   int64 `json:"cooldown_epochs"`
	MaxExpirySeconds int64 `json:"max_expiry_seconds"`

	// The validator committee (M4). With at least MinValidators joined active snodes,
	// they alone validate (up to MaxValidators, weighted by stake); with fewer, the
	// genesis validators stay in as a bootstrap.
	MinValidators int `json:"min_validators"`
	MaxValidators int `json:"max_validators"`
	// a validator that misses more than this share of an epoch's blocks leaves the
	// committee until it joins again (basis points)
	MaxMissedBps uint64 `json:"max_missed_bps"`

	// payment proofs for an epoch are accepted for this many epochs (M7)
	PaymentWindowEpochs int64 `json:"payment_window_epochs"`

	// Mining for access (G2): a client keeps access while its gateway measures at least
	// MinHashrate; leases last at most LeaseSeconds and are renewed every half of it;
	// a client at MinHashrate finds a pseudo-share about every PseudoShareSeconds.
	MinHashrate        uint64 `json:"min_hashrate"`
	LeaseSeconds       int64  `json:"lease_seconds"`
	PseudoShareSeconds int64  `json:"pseudo_share_seconds"`

	// what a session pass costs (piconero); 0 = DefaultPassPrice. Left out of the state
	// when 0, so a ledger older than passes still replays to the same app hashes.
	PassPrice uint64 `json:"pass_price,omitempty"`
}

// DefaultPassPrice: 0.01 XMR for access without mining until the client disconnects
// (decided 2026-12-22).
const DefaultPassPrice = Atomic / 100

func (p Params) PassCost() uint64 {
	if p.PassPrice == 0 {
		return DefaultPassPrice
	}
	return p.PassPrice
}

// DefaultParams: 50 XMR, operator at least 25 %, at most 10 contributors (decided
// 2026-11-29).
var DefaultParams = Params{
	EpochBlocks:      100,
	PayeesPerEpoch:   3,
	MoneroNetwork:    "stagenet",
	StakeRequired:    50 * Atomic,
	OperatorMinBps:   2500,
	MaxContributors:  10,
	Confirmations:    10,
	CooldownEpochs:   1,
	MaxExpirySeconds: 14 * 24 * 3600,
	MinValidators:    4,
	MaxValidators:    100,
	MaxMissedBps:     5000,

	PaymentWindowEpochs: 10,

	MinHashrate:        500,
	LeaseSeconds:       120,
	PseudoShareSeconds: 10,
}

func (p Params) Validate() error {
	switch {
	case p.EpochBlocks <= 0 || p.PayeesPerEpoch <= 0:
		return errors.New("epoch_blocks and payees_per_epoch must be positive")
	case addressPrefixes[p.MoneroNetwork] == [3]uint64{}:
		return fmt.Errorf("monero_network must be mainnet, stagenet or testnet, not %q", p.MoneroNetwork)
	case p.StakeRequired == 0:
		return errors.New("stake_required must be positive")
	case p.OperatorMinBps == 0 || p.OperatorMinBps > 10000:
		return errors.New("operator_min_bps must be 1..10000")
	case p.MaxContributors < 1 || p.MaxContributors > 15:
		return errors.New("max_contributors must be 1..15 (a payout needs one output each plus change)")
	case p.MaxExpirySeconds <= 0:
		return errors.New("max_expiry_seconds must be positive")
	case p.MinValidators < 1 || p.MaxValidators < p.MinValidators:
		return errors.New("need 1 <= min_validators <= max_validators")
	case p.MaxMissedBps == 0 || p.MaxMissedBps > 10000:
		return errors.New("max_missed_bps must be 1..10000")
	case p.PaymentWindowEpochs < 1:
		return errors.New("payment_window_epochs must be positive")
	case p.MinHashrate == 0:
		return errors.New("min_hashrate must be positive")
	case p.LeaseSeconds < 20 || p.LeaseSeconds%2 != 0:
		return errors.New("lease_seconds must be even and at least 20")
	case p.PseudoShareSeconds < 1 || p.PseudoShareSeconds*2 > p.LeaseSeconds:
		return errors.New("pseudo_share_seconds must be 1..lease_seconds/2")
	}
	return nil
}

// OperatorMin is the smallest stake the operator may put up.
func (p Params) OperatorMin() uint64 {
	q, r := p.StakeRequired/10000, p.StakeRequired%10000 // no overflow for any stake
	return q*p.OperatorMinBps + ceilDiv(r*p.OperatorMinBps, 10000)
}

func ceilDiv(a, b uint64) uint64 { return (a + b - 1) / b }

type Reserved struct {
	Address string `json:"address"`
	Amount  uint64 `json:"amount"`
}

type Contribution struct {
	Address   string   `json:"address"`
	Amount    uint64   `json:"amount"` // counted toward the stake
	KeyImages []string `json:"key_images"`
	Height    int64    `json:"height"`
	// the Monero anchor when it was staked: spend watchers scan from here
	AnchorHeight uint64 `json:"anchor_height"`
}

type Snode struct {
	Pubkey           string         `json:"pubkey"`
	Operator         string         `json:"operator"`
	FeeBps           uint64         `json:"fee_bps"`
	Reserved         []Reserved     `json:"reserved"`
	Contributions    []Contribution `json:"contributions"` // [0] is the operator
	Status           string         `json:"status"`
	RegisteredHeight int64          `json:"registered_height"`
	ActiveSince      int64          `json:"active_since"`
	LastPaidEpoch    int64          `json:"last_paid_epoch"` // -1 until first paid
	LastPaidSeq      int64          `json:"last_paid_seq"`
	// joined the validator committee (validator_join); cleared when it misses too many
	// blocks or stops being active, so it must join again
	Validator bool `json:"validator"`

	// lease_config (G2): the gateway's lease-signing key (RSA modulus, hex; only snodes
	// that run a mining gateway) and the host:port of its lease service's gossip
	// endpoint (every snode that admits clients). LeaseNonce orders the updates.
	LeaseKey   string `json:"lease_key,omitempty"`
	Gossip     string `json:"gossip,omitempty"`
	LeaseNonce uint64 `json:"lease_nonce,omitempty"`
}

func (sn *Snode) Total() uint64 {
	var t uint64
	for _, c := range sn.Contributions {
		t += c.Amount
	}
	return t
}

func (sn *Snode) contributor(addr string) int {
	for i, c := range sn.Contributions {
		if c.Address == addr {
			return i
		}
	}
	return -1
}

// unfilledReserved are reserved spots whose holder hasn't contributed yet.
func (sn *Snode) unfilledReserved() (spots []Reserved, sum uint64) {
	for _, r := range sn.Reserved {
		if sn.contributor(r.Address) < 0 {
			spots = append(spots, r)
			sum += r.Amount
		}
	}
	return
}

// Share is one payout output: the fraction of each payment an address gets, in parts
// per million.
type Share struct {
	Address string `json:"address"`
	PPM     uint64 `json:"ppm"`
}

// Split is how a payment to this snode is divided: the operator's fee first, the rest
// by stake. Rounding remainders go to the operator. Payers read this from the ledger.
func (sn *Snode) Split() []Share {
	total := sn.Total()
	if total == 0 {
		return nil
	}
	const whole = 1_000_000
	fee := whole * sn.FeeBps / 10000
	rest := uint64(whole) - fee
	shares := make([]Share, len(sn.Contributions))
	given := uint64(0)
	for i, c := range sn.Contributions {
		ppm := mulDiv(rest, c.Amount, total)
		shares[i] = Share{Address: c.Address, PPM: ppm}
		given += ppm
	}
	shares[0].PPM += fee + (rest - given)
	return shares
}

// mulDiv is a*b/c with a 128-bit product. Callers keep the result below 2^64.
func mulDiv(a, b, c uint64) uint64 {
	hi, lo := bits.Mul64(a, b)
	q, _ := bits.Div64(hi, lo, c)
	return q
}

// ScheduledPayee is one payee of an epoch, with its split frozen when the epoch began
// (payers pay by that split even if a contributor leaves meanwhile) and what proven
// payments have credited it so far.
type ScheduledPayee struct {
	Snode string  `json:"snode"`
	Split []Share `json:"split"`
	Paid  uint64  `json:"paid"` // piconero, as credited by the split
}

// PayeeEpoch is an epoch's payee schedule. Payments must be in Monero blocks no older
// than AnchorHeight, the Monero anchor when the epoch began.
type PayeeEpoch struct {
	Epoch        int64            `json:"epoch"`
	AnchorHeight uint64           `json:"anchor_height"`
	Payees       []ScheduledPayee `json:"payees"`
}

// Payment is a proven Monero payment to a payee snode's contributors.
type Payment struct {
	Epoch    int64        `json:"epoch"`
	Snode    string       `json:"snode"`
	TxID     string       `json:"txid"`
	TxHeight uint64       `json:"tx_height"`
	Height   int64        `json:"height"` // ledger block
	Credited uint64       `json:"credited"`
	Outputs  []PaidOutput `json:"outputs"`
}

type PaidOutput struct {
	Address string `json:"address"`
	Amount  uint64 `json:"amount"`
}

// MaxPayments is how many recent payments the state keeps in full; totals are kept
// for all of them.
const MaxPayments = 500

type Anchor struct {
	Height uint64 `json:"height"`
	Hash   string `json:"hash"`
}

// State is everything the ledger agrees on. It holds no funds: it records who is
// registered, what stake backs them, and whose turn it is to be paid.
type State struct {
	Params Params            `json:"params"`
	Height int64             `json:"height"`
	Time   int64             `json:"time"` // unix seconds of the last block
	Epoch  int64             `json:"epoch"`
	Snodes map[string]*Snode `json:"snodes"`
	// key image -> snode pubkey, for every output currently backing a stake
	KeyImages map[string]string `json:"key_images"`
	// key image -> last epoch it stays reserved after a withdraw or deregister
	Cooldown map[string]int64 `json:"cooldown"`
	// sha256 of every reserve proof and wallet signature ever accepted: no replays
	Used      map[string]bool `json:"used"`
	Anchor    Anchor          `json:"anchor"`
	Payees    []string        `json:"payees"`
	PayoutSeq int64           `json:"payout_seq"`

	// the committee: ed25519 pubkey (hex) -> voting power. A snode validates with its
	// llarpd identity key, so snode pubkey = validator pubkey.
	Validators map[string]int64 `json:"validators"`
	// the genesis validators, kept until enough snodes have joined
	Genesis map[string]int64 `json:"genesis"`
	// blocks each validator signed this epoch, and blocks in this epoch so far
	Signed      map[string]int64 `json:"signed"`
	EpochBlocks int64            `json:"epoch_blocks"`

	// M7: recent payee schedules (payments are accepted while their epoch is here),
	// recent proven payments, and every address's total rewards received
	Schedule []PayeeEpoch      `json:"schedule"`
	Payments []Payment         `json:"payments"`
	Rewards  map[string]uint64 `json:"rewards"`

	// Monero txid -> the session pass it paid for. Absent until the first claim, so
	// history from before passes keeps its app hashes.
	Passes map[string]PassClaim `json:"passes,omitempty"`
}

type PassClaim struct {
	Session string `json:"session"`
	Gateway string `json:"gateway"`
	Height  int64  `json:"height"` // ledger block
}

func NewState(p Params) *State {
	return &State{
		Params: p, Snodes: map[string]*Snode{}, KeyImages: map[string]string{},
		Cooldown: map[string]int64{}, Used: map[string]bool{}, Payees: []string{},
		Validators: map[string]int64{}, Genesis: map[string]int64{}, Signed: map[string]int64{},
		Schedule: []PayeeEpoch{}, Payments: []Payment{}, Rewards: map[string]uint64{},
	}
}

// Hash is the app hash: encoding/json sorts map keys, so the encoding is deterministic.
func (s *State) Hash() []byte {
	b, err := json.Marshal(s)
	if err != nil {
		panic(err) // only plain data types: can't fail
	}
	h := sha256.Sum256(b)
	return h[:]
}

func (s *State) Clone() *State {
	b, err := json.Marshal(s)
	if err != nil {
		panic(err)
	}
	c := NewState(s.Params)
	if err := json.Unmarshal(b, c); err != nil {
		panic(err)
	}
	return c
}

func usedKey(s string) string {
	h := sha256.Sum256([]byte(s))
	return fmt.Sprintf("%x", h)
}

// keyImagesFree rejects outputs already backing a stake or still cooling down.
func (s *State) keyImagesFree(kis []string) error {
	for _, ki := range kis {
		if pk, ok := s.KeyImages[ki]; ok {
			return fmt.Errorf("output %s… already backs snode %s…", ki[:12], pk[:12])
		}
		if until, ok := s.Cooldown[ki]; ok && until >= s.Epoch {
			return fmt.Errorf("output %s… is cooling down until epoch %d", ki[:12], until)
		}
	}
	return nil
}

func (s *State) addContribution(sn *Snode, c Contribution) {
	sn.Contributions = append(sn.Contributions, c)
	for _, ki := range c.KeyImages {
		s.KeyImages[ki] = sn.Pubkey
		delete(s.Cooldown, ki)
	}
}

// removeContribution drops contribution i. cool puts its outputs on cooldown (a
// voluntary exit); a spent output needs none.
func (s *State) removeContribution(sn *Snode, i int, cool bool) {
	for _, ki := range sn.Contributions[i].KeyImages {
		delete(s.KeyImages, ki)
		if cool {
			s.Cooldown[ki] = s.Epoch + s.Params.CooldownEpochs
		}
	}
	sn.Contributions = append(sn.Contributions[:i], sn.Contributions[i+1:]...)
}

func (s *State) deregister(sn *Snode, cool bool) {
	for len(sn.Contributions) > 0 {
		s.removeContribution(sn, 0, cool)
	}
	delete(s.Snodes, sn.Pubkey)
}

// updateStatus makes a snode active once its stake is complete, and pending when it
// falls short again. A newly active snode joins the back of the payout queue.
func (s *State) updateStatus(sn *Snode) {
	full := len(sn.Contributions) > 0 && sn.Contributions[0].Address == sn.Operator &&
		sn.Total() >= s.Params.StakeRequired
	switch {
	case full && sn.Status != StatusActive:
		sn.Status = StatusActive
		sn.ActiveSince = s.Height
		sn.LastPaidSeq = s.PayoutSeq
	case !full && sn.Status == StatusActive:
		sn.Status = StatusPending
	}
	if sn.Status != StatusActive {
		sn.Validator = false // only active snodes validate
	}
}

// pruneCooldown forgets key images whose cooldown has passed, so state doesn't grow.
func (s *State) pruneCooldown() {
	for ki, until := range s.Cooldown {
		if until < s.Epoch {
			delete(s.Cooldown, ki)
		}
	}
}

// nextPayees takes the K active snodes that have waited longest since their last
// payout (Oxen's reward queue) and moves them to the back. Ordering by a payout
// sequence number keeps it a true round robin.
func (s *State) nextPayees() []string {
	var queue []*Snode
	for _, sn := range s.Snodes {
		if sn.Status == StatusActive {
			queue = append(queue, sn)
		}
	}
	sort.Slice(queue, func(i, j int) bool {
		if queue[i].LastPaidSeq != queue[j].LastPaidSeq {
			return queue[i].LastPaidSeq < queue[j].LastPaidSeq
		}
		return queue[i].Pubkey < queue[j].Pubkey
	})
	n := s.Params.PayeesPerEpoch
	if n > len(queue) {
		n = len(queue)
	}
	payees := make([]string, 0, n)
	for _, sn := range queue[:n] {
		s.PayoutSeq++
		sn.LastPaidSeq = s.PayoutSeq
		sn.LastPaidEpoch = s.Epoch
		payees = append(payees, sn.Pubkey)
	}
	return payees
}

// ---------------------------------------------------------------- committee

// ValidatorAddress is CometBFT's address for an ed25519 pubkey: the first 20 bytes of
// its SHA-256, in hex.
func ValidatorAddress(pubkeyHex string) string {
	pk, _ := hex.DecodeString(pubkeyHex)
	h := sha256.Sum256(pk)
	return strings.ToUpper(hex.EncodeToString(h[:20]))
}

// stakePower is a snode's voting power: its stake in whole XMR (at least 1).
func stakePower(sn *Snode) int64 {
	p := int64(sn.Total() / Atomic)
	if p < 1 {
		p = 1
	}
	return p
}

// nextValidators picks the committee for the coming epoch. Eligible: active snodes that
// joined. With at least MinValidators of them, they alone validate; if there are more
// than MaxValidators, a stake-weighted sample is taken, seeded by the Monero anchor so
// nobody can steer it. With fewer, the genesis validators stay in alongside them.
//
// The sample ranks each snode by hash(seed, pubkey) / power and keeps the lowest: more
// stake, better odds. Integer arithmetic only, so every validator gets the same answer.
func (s *State) nextValidators() map[string]int64 {
	type cand struct {
		pk    string
		power int64
		rank  *big.Int
	}
	seed := fmt.Sprintf("%s/%d", s.Anchor.Hash, s.Epoch)
	var eligible []cand
	for pk, sn := range s.Snodes {
		if sn.Status == StatusActive && sn.Validator {
			h := sha256.Sum256([]byte(seed + "/" + pk))
			r := new(big.Int).SetBytes(h[:])
			r.Div(r, big.NewInt(stakePower(sn)))
			eligible = append(eligible, cand{pk, stakePower(sn), r})
		}
	}
	sort.Slice(eligible, func(i, j int) bool {
		if c := eligible[i].rank.Cmp(eligible[j].rank); c != 0 {
			return c < 0
		}
		return eligible[i].pk < eligible[j].pk
	})
	next := map[string]int64{}
	if len(eligible) < s.Params.MinValidators {
		for pk, p := range s.Genesis {
			next[pk] = p
		}
	}
	for i, c := range eligible {
		if i >= s.Params.MaxValidators {
			break
		}
		next[c.pk] = c.power
	}
	return next
}

// recordVotes counts which validators signed the previous block.
func (s *State) recordVotes(signers []string) {
	s.EpochBlocks++
	for _, pk := range signers {
		s.Signed[pk]++
	}
}

// jailAbsent clears the validator flag of committee snodes that missed too many of this
// epoch's blocks, then starts counting afresh.
func (s *State) jailAbsent() []string {
	var jailed []string
	if s.EpochBlocks > 0 {
		for pk := range s.Validators {
			sn, ok := s.Snodes[pk]
			if !ok || !sn.Validator {
				continue
			}
			missed := s.EpochBlocks - s.Signed[pk]
			if uint64(missed)*10000 > s.Params.MaxMissedBps*uint64(s.EpochBlocks) {
				sn.Validator = false
				jailed = append(jailed, pk)
			}
		}
	}
	sort.Strings(jailed)
	s.Signed = map[string]int64{}
	s.EpochBlocks = 0
	return jailed
}

// StakedKeyImages: every staked output's key image, with the Monero height to scan from.
func (s *State) StakedKeyImages() map[string]uint64 {
	out := map[string]uint64{}
	for _, sn := range s.Snodes {
		for _, c := range sn.Contributions {
			for _, ki := range c.KeyImages {
				out[ki] = c.AnchorHeight
			}
		}
	}
	return out
}

// updateCommittee replaces the validator set with nextValidators and returns the
// changes for CometBFT (power 0 removes). It never empties the set: a chain without
// validators can't make blocks.
func (s *State) updateCommittee() []abcitypes.ValidatorUpdate {
	next := s.nextValidators()
	if len(next) == 0 {
		return nil
	}
	var keys []string
	for pk := range s.Validators {
		if _, ok := next[pk]; !ok {
			keys = append(keys, pk)
		}
	}
	for pk, p := range next {
		if s.Validators[pk] != p {
			keys = append(keys, pk)
		}
	}
	sort.Strings(keys)
	var updates []abcitypes.ValidatorUpdate
	for _, pk := range keys {
		raw, _ := hex.DecodeString(pk)
		updates = append(updates, abcitypes.Ed25519ValidatorUpdate(raw, next[pk])) // 0 if absent
	}
	s.Validators = next
	return updates
}

// WhitelistText is the ledger's snode list in the format llarpd's [router]
// ledger-whitelist option reads: "active <pubkey>" (may carry paths) and
// "pending <pubkey>" (registered, may connect, carries no paths), sorted; and (G3)
// "gateway <pubkey>" for each active snode with a lease key, a mining gateway that clients
// without a lease may still reach.
func WhitelistText(s *State) string {
	var active, pending, gateways []string
	for pk, sn := range s.Snodes {
		if sn.Status == StatusActive {
			active = append(active, pk)
			if sn.LeaseKey != "" {
				gateways = append(gateways, pk)
			}
		} else {
			pending = append(pending, pk)
		}
	}
	sort.Strings(active)
	sort.Strings(pending)
	var b strings.Builder
	fmt.Fprintf(&b, "# snode ledger whitelist for llarpd, height %d; written by llarp-ledgerd\n", s.Height)
	for _, pk := range active {
		b.WriteString("active " + pk + "\n")
	}
	for _, pk := range pending {
		b.WriteString("pending " + pk + "\n")
	}
	sort.Strings(gateways)
	for _, pk := range gateways {
		b.WriteString("gateway " + pk + "\n")
	}
	return b.String()
}

// ---------------------------------------------------------------- payouts (M7)

// schedulePayees records this epoch's payees with their splits frozen, and forgets
// epochs whose payment window has closed.
func (s *State) schedulePayees() {
	pe := PayeeEpoch{Epoch: s.Epoch, AnchorHeight: s.Anchor.Height, Payees: []ScheduledPayee{}}
	for _, pk := range s.Payees {
		if sn, ok := s.Snodes[pk]; ok {
			pe.Payees = append(pe.Payees, ScheduledPayee{Snode: pk, Split: sn.Split()})
		}
	}
	s.Schedule = append(s.Schedule, pe)
	keep := s.Schedule[:0]
	for _, e := range s.Schedule {
		if e.Epoch > s.Epoch-s.Params.PaymentWindowEpochs {
			keep = append(keep, e)
		}
	}
	s.Schedule = keep
}

func (s *State) scheduled(epoch int64) *PayeeEpoch {
	for i := range s.Schedule {
		if s.Schedule[i].Epoch == epoch {
			return &s.Schedule[i]
		}
	}
	return nil
}

// Credit is how much of a payment counts: the largest amount whose split the outputs
// fully cover, so overpaying one contributor earns nothing extra and underpaying one
// lowers the whole payment. Every contributor with a share must be paid.
func Credit(split []Share, outputs []PaidOutput) (uint64, error) {
	const whole = 1_000_000
	received := map[string]uint64{}
	for _, o := range outputs {
		received[o.Address] = o.Amount
	}
	var credit uint64
	first := true
	for _, sh := range split {
		if sh.PPM == 0 {
			continue
		}
		r, ok := received[sh.Address]
		if !ok {
			return 0, fmt.Errorf("contributor %s… isn't paid in this proof", short(sh.Address))
		}
		c := mulDiv(r, whole, sh.PPM)
		if first || c < credit {
			credit, first = c, false
		}
	}
	for _, o := range outputs { // in order, so the error is the same on every node
		found := false
		for _, sh := range split {
			found = found || sh.Address == o.Address
		}
		if !found {
			return 0, fmt.Errorf("%s… isn't a contributor of this snode in that epoch", short(o.Address))
		}
	}
	if credit == 0 {
		return 0, errors.New("nothing credited: the outputs don't follow the split")
	}
	return credit, nil
}

// PayAmounts divides a payment of total piconero by split, as payers should: each
// contributor its share rounded down, the operator (first) the remainder.
func PayAmounts(split []Share, total uint64) []PaidOutput {
	out := make([]PaidOutput, len(split))
	given := uint64(0)
	for i := len(split) - 1; i >= 0; i-- {
		out[i] = PaidOutput{Address: split[i].Address}
		if i > 0 {
			out[i].Amount = mulDiv(total, split[i].PPM, 1_000_000)
			given += out[i].Amount
		}
	}
	if len(out) > 0 {
		out[0].Amount = total - given
	}
	return out
}

func paymentKey(txid, address string) string { return usedKey("payment/" + txid + "/" + address) }
