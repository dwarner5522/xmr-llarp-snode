package app

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math/big"
	"os"
	"strings"
	"testing"
	"time"

	abcitypes "github.com/cometbft/cometbft/abci/types"
	cmtlog "github.com/cometbft/cometbft/libs/log"
	cmtproto "github.com/cometbft/cometbft/proto/tendermint/types"

	"github.com/dwarner5522/xmr-llarp-snode/ledgerd/monero"
)

const testChain = "llarp-monero-test"

// ---------------------------------------------------------------- encoders for tests

func base58Encode(b []byte) string {
	var out strings.Builder
	for len(b) > 0 {
		n := 8
		if len(b) < n {
			n = len(b)
		}
		v := new(big.Int).SetBytes(b[:n])
		chars := make([]byte, b58BlockLen[n])
		for i := len(chars) - 1; i >= 0; i-- {
			m := new(big.Int)
			v.DivMod(v, big.NewInt(58), m)
			chars[i] = b58Alphabet[m.Int64()]
		}
		out.Write(chars)
		b = b[n:]
	}
	return out.String()
}

func putVarint(buf *bytes.Buffer, v uint64) {
	var tmp [10]byte
	n := binary.PutUvarint(tmp[:], v)
	buf.Write(tmp[:n])
}

func randBytes(n int) []byte {
	b := make([]byte, n)
	rand.Read(b)
	return b
}

func makeAddress(network string, kind int) string {
	var buf bytes.Buffer
	putVarint(&buf, addressPrefixes[network][kind])
	buf.Write(randBytes(64))
	buf.Write(keccak(buf.Bytes())[:4])
	return base58Encode(buf.Bytes())
}

type output struct{ txid, ki []byte }

// makeProof builds a well-formed ReserveProofV2 with these outputs (signatures are
// random: the fake Monero decides validity).
func makeProof(outs ...output) string {
	var buf bytes.Buffer
	putVarint(&buf, uint64(len(outs)))
	for i, o := range outs {
		putVarint(&buf, 0)
		buf.Write(o.txid)
		putVarint(&buf, uint64(i))
		buf.Write(randBytes(32))
		buf.Write(o.ki)
		buf.Write(randBytes(128))
	}
	putVarint(&buf, 1)
	putVarint(&buf, 2)
	buf.Write(randBytes(96))
	return reserveProofHeader + base58Encode(buf.Bytes())
}

// ---------------------------------------------------------------- fake Monero

type fakeMonero struct {
	height   uint64
	proofs   map[string]fakeProof // proof -> what it proves
	txs      map[string]monero.TxInfo
	sigs     map[string][2]string // signature -> address, data
	blocks   map[uint64][]string  // Monero height -> tx hashes in that block
	down     bool
	txProofs map[string]fakeTxProof // tx proof -> what it proves
}

type fakeTxProof struct {
	txid, address, message string
	received               uint64
}

func (f *fakeMonero) CheckTxProof(t, a, m, s string) (monero.TxProofCheck, error) {
	if f.down {
		return monero.TxProofCheck{}, errors.New("node down")
	}
	p, ok := f.txProofs[s]
	if !ok || p.txid != t || p.address != a || p.message != m {
		return monero.TxProofCheck{}, nil
	}
	return monero.TxProofCheck{Good: true, Received: p.received}, nil
}

type fakeProof struct {
	address, message string
	total, spent     uint64
}

func newFake() *fakeMonero {
	return &fakeMonero{height: 1000, proofs: map[string]fakeProof{}, txs: map[string]monero.TxInfo{}, sigs: map[string][2]string{}, blocks: map[uint64][]string{}, txProofs: map[string]fakeTxProof{}}
}

func (f *fakeMonero) Height() (uint64, error) {
	if f.down {
		return 0, errors.New("node down")
	}
	return f.height, nil
}
func (f *fakeMonero) BlockHash(h uint64) (string, error) { return fmt.Sprintf("%064x", h), nil }
func (f *fakeMonero) BlockTxHashes(h uint64) ([]string, error) {
	if f.down {
		return nil, errors.New("node down")
	}
	return f.blocks[h], nil
}
func (f *fakeMonero) Txs(hs []string) (map[string]monero.TxInfo, error) {
	if f.down {
		return nil, errors.New("node down")
	}
	out := map[string]monero.TxInfo{}
	for _, h := range hs {
		out[h] = f.txs[h]
	}
	return out, nil
}
func (f *fakeMonero) CheckReserveProof(a, m, s string) (monero.ReserveCheck, error) {
	if f.down {
		return monero.ReserveCheck{}, errors.New("node down")
	}
	p, ok := f.proofs[s]
	if !ok || p.address != a || p.message != m {
		return monero.ReserveCheck{}, nil
	}
	return monero.ReserveCheck{Good: true, Total: p.total, Spent: p.spent}, nil
}
func (f *fakeMonero) VerifySignature(a, d, s string) (bool, error) {
	v, ok := f.sigs[s]
	return ok && v[0] == a && v[1] == d, nil
}

// stake makes a proof of amount XMR for address toward snode, from fresh outputs mined
// at height 100 (deeply confirmed), and returns it with its key images.
func (f *fakeMonero) stake(snode, address string, amount uint64, outs ...output) (string, []string) {
	if len(outs) == 0 {
		outs = []output{{randBytes(32), randBytes(32)}}
	}
	var kis []string
	for _, o := range outs {
		h := hex.EncodeToString(o.txid)
		f.txs[h] = monero.TxInfo{Hash: h, Found: true, BlockHeight: 100}
		kis = append(kis, hex.EncodeToString(o.ki))
	}
	proof := makeProof(outs...)
	f.proofs[proof] = fakeProof{address: address, message: StakeMessage(testChain, snode, address), total: amount}
	return proof, kis
}

func (f *fakeMonero) sign(address, data string) string {
	s := "SigV2" + hex.EncodeToString(randBytes(16))
	f.sigs[s] = [2]string{address, data}
	return s
}

// ---------------------------------------------------------------- harness

type harness struct {
	signers []string // validator pubkeys that sign each block (nil: all of them)
	updates []abcitypes.ValidatorUpdate
	t       *testing.T
	app     *App
	m       *fakeMonero
	now     time.Time
	h       int64
	addr    map[string]string
}

func newHarness(t *testing.T, mutate func(*Params), genesis ...snodeKey) *harness {
	m := newFake()
	a := New(cmtlog.NewNopLogger(), m)
	p := DefaultParams
	p.EpochBlocks = 5
	if mutate != nil {
		mutate(&p)
	}
	gen, _ := json.Marshal(map[string]any{"params": p})
	now := time.Unix(1_800_000_000, 0)
	var vals []abcitypes.ValidatorUpdate
	for _, g := range genesis {
		vals = append(vals, abcitypes.Ed25519ValidatorUpdate(g.priv.Public().(ed25519.PublicKey), 10))
	}
	if _, err := a.InitChain(context.Background(), &abcitypes.RequestInitChain{ChainId: testChain, AppStateBytes: gen, Time: now, Validators: vals}); err != nil {
		t.Fatal(err)
	}
	return &harness{t: t, app: a, m: m, now: now, addr: map[string]string{}, signers: nil}
}

func (h *harness) address(name string) string {
	if a, ok := h.addr[name]; ok {
		return a
	}
	h.addr[name] = makeAddress(h.app.committed.Params.MoneroNetwork, 0)
	return h.addr[name]
}

func (h *harness) checkTx(raw []byte) (uint32, string) {
	r, err := h.app.CheckTx(context.Background(), &abcitypes.RequestCheckTx{Tx: raw, Type: abcitypes.CheckTxType_New})
	if err != nil {
		h.t.Fatal(err)
	}
	return r.Code, r.Log
}

// block runs one block through ProcessProposal (as every validator would), then
// FinalizeBlock and Commit, and returns each transaction's result.
func (h *harness) block(txs ...[]byte) []*abcitypes.ExecTxResult {
	h.h++
	h.now = h.now.Add(time.Minute)
	pp, err := h.app.ProcessProposal(context.Background(), &abcitypes.RequestProcessProposal{Txs: txs, Height: h.h})
	if err != nil {
		h.t.Fatal(err)
	}
	if pp.Status != abcitypes.ResponseProcessProposal_ACCEPT {
		h.t.Fatalf("block %d rejected", h.h)
	}
	var votes []abcitypes.VoteInfo
	for pk := range h.app.committed.Validators {
		signs := h.signers == nil
		for _, s := range h.signers {
			signs = signs || s == pk
		}
		flag := cmtproto.BlockIDFlagAbsent
		if signs {
			flag = cmtproto.BlockIDFlagCommit
		}
		addr, _ := hex.DecodeString(ValidatorAddress(pk))
		votes = append(votes, abcitypes.VoteInfo{Validator: abcitypes.Validator{Address: addr, Power: 1}, BlockIdFlag: flag})
	}
	res, err := h.app.FinalizeBlock(context.Background(), &abcitypes.RequestFinalizeBlock{Txs: txs, Height: h.h, Time: h.now,
		DecidedLastCommit: abcitypes.CommitInfo{Votes: votes}})
	h.updates = append(h.updates, res.ValidatorUpdates...)
	if err != nil {
		h.t.Fatal(err)
	}
	h.app.Commit(context.Background(), &abcitypes.RequestCommit{})
	return res.TxResults
}

// mustOK runs tx through CheckTx and a block, failing unless both accept it.
func (h *harness) mustOK(raw []byte) string {
	h.t.Helper()
	if code, log := h.checkTx(raw); code != CodeOK {
		h.t.Fatalf("CheckTx: code %d: %s", code, log)
	}
	r := h.block(raw)[0]
	if r.Code != CodeOK {
		h.t.Fatalf("FinalizeBlock: code %d: %s", r.Code, r.Log)
	}
	return r.Log
}

func (h *harness) mustReject(raw []byte, want uint32, contains string) {
	h.t.Helper()
	code, log := h.checkTx(raw)
	if code != want || !strings.Contains(log, contains) {
		h.t.Fatalf("want code %d containing %q, got %d: %s", want, contains, code, log)
	}
}

type snodeKey struct {
	priv ed25519.PrivateKey
	pk   string
}

func newSnode() snodeKey {
	_, priv, _ := ed25519.GenerateKey(rand.Reader)
	return snodeKey{priv, hex.EncodeToString(priv.Public().(ed25519.PublicKey))}
}

func (h *harness) registerTx(sn snodeKey, operator string, amount, feeBps uint64, reserved []Reserved, proof string) []byte {
	if reserved == nil {
		reserved = []Reserved{}
	}
	p, err := PrepareRegistration(testChain, Registration{
		SnodePubkey: sn.pk, Operator: operator, OperatorAmount: amount, FeeBps: feeBps,
		Reserved: reserved, Expiry: h.now.Add(24 * time.Hour).Unix(),
	}, sn.priv)
	if err != nil {
		h.t.Fatal(err)
	}
	raw, err := RegisterTx(p, proof)
	if err != nil {
		h.t.Fatal(err)
	}
	return raw
}

// register registers sn with an operator stake of amount XMR.
func (h *harness) register(sn snodeKey, operator string, amount uint64, reserved ...Reserved) string {
	proof, _ := h.m.stake(sn.pk, operator, amount)
	return h.mustOK(h.registerTx(sn, operator, amount, 500, reserved, proof))
}

func (h *harness) contributeTx(sn snodeKey, addr string, amount uint64) []byte {
	proof, _ := h.m.stake(sn.pk, addr, amount)
	raw, _ := UnsignedTx(TxContribute, ContributeBody{SnodePubkey: sn.pk, Address: addr, Amount: amount, Proof: proof})
	return raw
}

func (h *harness) snode(sn snodeKey) *Snode { return h.app.committed.Snodes[sn.pk] }

const X = Atomic // one XMR

// ---------------------------------------------------------------- tests

func TestParamsDecided(t *testing.T) {
	p := DefaultParams
	if p.StakeRequired != 50*X || p.OperatorMinBps != 2500 || p.MaxContributors != 10 {
		t.Fatalf("defaults drifted from the decision: %+v", p)
	}
	if p.OperatorMin() != 12_500_000_000_000 {
		t.Fatalf("operator minimum = %d", p.OperatorMin())
	}
}

func TestRealProofDecodes(t *testing.T) {
	b, err := os.ReadFile("testdata/real_proofs.json")
	if err != nil {
		t.Fatal(err)
	}
	var fx struct {
		Address   string            `json:"address"`
		Proofs    []string          `json:"proofs"`
		KeyImages map[string]string `json:"key_images"`
	}
	json.Unmarshal(b, &fx)
	for _, p := range fx.Proofs {
		entries, err := DecodeReserveProof(p)
		if err != nil {
			t.Fatal(err)
		}
		for _, e := range entries {
			if fx.KeyImages[e.KeyImage] != e.TxID {
				t.Fatalf("entry %+v doesn't match the wallet's outputs", e)
			}
		}
	}
	if err := ValidateAddress(fx.Address, "mainnet"); err != nil {
		t.Fatal(err)
	}
}

func TestDecodeRejectsDuplicatesAndJunk(t *testing.T) {
	o := output{randBytes(32), randBytes(32)}
	if _, err := DecodeReserveProof(makeProof(o, o)); err == nil || !strings.Contains(err.Error(), "twice") {
		t.Fatalf("a proof listing one output twice must be rejected: %v", err)
	}
	same := output{randBytes(32), o.ki}
	if _, err := DecodeReserveProof(makeProof(o, same)); err == nil {
		t.Fatal("a repeated key image must be rejected")
	}
	good := makeProof(o)
	for _, bad := range []string{"ReserveProofV1" + good[14:], good[:len(good)-3], good + "11", "nope"} {
		if _, err := DecodeReserveProof(bad); err == nil {
			t.Fatalf("accepted %q…", bad[:20])
		}
	}
}

func TestAddresses(t *testing.T) {
	a := makeAddress("stagenet", 0)
	if err := ValidateAddress(a, "stagenet"); err != nil {
		t.Fatal(err)
	}
	if ValidateAddress(a, "mainnet") == nil {
		t.Fatal("stagenet address accepted on mainnet")
	}
	if err := ValidateAddress(makeAddress("stagenet", 1), "stagenet"); err == nil || !strings.Contains(err.Error(), "subaddress") {
		t.Fatalf("subaddress: %v", err)
	}
	bad := []byte(a)
	bad[10] ^= 1
	if ValidateAddress(string(bad), "stagenet") == nil {
		t.Fatal("checksum not checked")
	}
}

func TestRegisterAndFillStake(t *testing.T) {
	h := newHarness(t, nil)
	sn := newSnode()
	op := h.address("op")

	// operator minimum is 25 % of 50 = 12.5 XMR
	proof, _ := h.m.stake(sn.pk, op, 12*X)
	h.mustReject(h.registerTx(sn, op, 12*X, 500, nil, proof), CodeBadTx, "at least 12.5 XMR")

	if got := h.register(sn, op, 20*X); got != StatusPending {
		t.Fatalf("status %s", got)
	}
	// 30 XMR left over 9 open spots: minimum 3.333333333334
	h.mustReject(h.contributeTx(sn, h.address("c1"), 3*X), CodeRejected, "minimum contribution is 3.333333333334")
	h.mustOK(h.contributeTx(sn, h.address("c1"), 15*X))
	if s := h.snode(sn).Status; s != StatusPending {
		t.Fatal(s)
	}
	h.mustReject(h.contributeTx(sn, h.address("c1"), 15*X), CodeRejected, "already contributes")
	// over-contributing counts only what's left
	if log := h.mustOK(h.contributeTx(sn, h.address("c2"), 40*X)); !strings.Contains(log, "15 XMR counted; snode active") {
		t.Fatal(log)
	}
	h.mustReject(h.contributeTx(sn, h.address("c3"), 5*X), CodeRejected, "fully staked")
	if tot := h.snode(sn).Total(); tot != 50*X {
		t.Fatal(tot)
	}
}

func TestMaxTenContributors(t *testing.T) {
	h := newHarness(t, nil)
	sn := newSnode()
	h.register(sn, h.address("op"), 12_500_000_000_000)
	// 37.5 XMR left over 9 spots: 4.166666666667 each; 9 of those fill it
	for i := 1; i <= 8; i++ {
		h.mustOK(h.contributeTx(sn, h.address(fmt.Sprint("c", i)), 4_166_666_666_667))
	}
	if n := len(h.snode(sn).Contributions); n != 9 {
		t.Fatal(n)
	}
	h.mustOK(h.contributeTx(sn, h.address("c9"), 10*X))
	if sn := h.snode(sn); len(sn.Contributions) != 10 || sn.Status != StatusActive {
		t.Fatalf("%d contributors, %s", len(sn.Contributions), sn.Status)
	}

	// a registration can't plan for more than 10
	sn2 := newSnode()
	var res []Reserved
	for i := 0; i < 10; i++ {
		res = append(res, Reserved{Address: h.address(fmt.Sprint("r", i)), Amount: X})
	}
	proof, _ := h.m.stake(sn2.pk, h.address("op2"), 13*X)
	h.mustReject(h.registerTx(sn2, h.address("op2"), 13*X, 0, res, proof), CodeBadTx, "at most 10 contributors")
}

func TestReservedSpots(t *testing.T) {
	h := newHarness(t, nil)
	sn := newSnode()
	friend := h.address("friend")
	h.register(sn, h.address("op"), 15*X, Reserved{Address: friend, Amount: 25 * X})
	// 35 left, 25 of it held for friend: 10 XMR free over 8 open spots
	if log := h.mustOK(h.contributeTx(sn, h.address("c1"), 11*X)); !strings.Contains(log, "10 XMR counted") {
		t.Fatal(log)
	}
	h.mustReject(h.contributeTx(sn, h.address("c2"), 2*X), CodeRejected, "rest of the stake is reserved")
	h.mustReject(h.contributeTx(sn, friend, 20*X), CodeRejected, "reserved spot needs at least 25 XMR")
	if log := h.mustOK(h.contributeTx(sn, friend, 25*X)); !strings.Contains(log, "active") {
		t.Fatal(log)
	}
}

func TestOneOutputBacksOneStake(t *testing.T) {
	h := newHarness(t, nil)
	a, b := newSnode(), newSnode()
	op := h.address("op")
	shared := output{randBytes(32), randBytes(32)}
	proofA, _ := h.m.stake(a.pk, op, 20*X, shared)
	h.mustOK(h.registerTx(a, op, 20*X, 0, nil, proofA))

	// the same coins can't back another snode...
	proofB, _ := h.m.stake(b.pk, op, 20*X, shared)
	h.mustReject(h.registerTx(b, op, 20*X, 0, nil, proofB), CodeRejected, "already backs snode")
	// ...or be counted twice for this one
	proofC, _ := h.m.stake(a.pk, h.address("c"), 20*X, shared)
	raw, _ := UnsignedTx(TxContribute, ContributeBody{SnodePubkey: a.pk, Address: h.address("c"), Amount: 20 * X, Proof: proofC})
	h.mustReject(raw, CodeRejected, "already backs snode")
}

func TestProofChecksAgainstMonero(t *testing.T) {
	h := newHarness(t, nil)
	sn := newSnode()
	op := h.address("op")

	// a proof made for another snode (wrong message) doesn't verify
	other := newSnode()
	wrong, _ := h.m.stake(other.pk, op, 20*X)
	h.mustReject(h.registerTx(sn, op, 20*X, 0, nil, wrong), CodeExternal, "doesn't verify")

	// a proof covering less than the stake claimed
	short, _ := h.m.stake(sn.pk, op, 19*X)
	h.mustReject(h.registerTx(sn, op, 20*X, 0, nil, short), CodeExternal, "less than the 20 XMR staked")

	// spent outputs
	spent, _ := h.m.stake(sn.pk, op, 20*X)
	fp := h.m.proofs[spent]
	fp.spent = X
	h.m.proofs[spent] = fp
	h.mustReject(h.registerTx(sn, op, 20*X, 0, nil, spent), CodeExternal, "already spent")

	// outputs too young: 9 of 10 confirmations
	young := output{randBytes(32), randBytes(32)}
	proofY, _ := h.m.stake(sn.pk, op, 20*X, young)
	ti := h.m.txs[hex.EncodeToString(young.txid)]
	ti.BlockHeight = h.m.height - 9
	h.m.txs[ti.Hash] = ti
	h.mustReject(h.registerTx(sn, op, 20*X, 0, nil, proofY), CodeExternal, "9 of 10 confirmations")

	// node down: refuse rather than guess
	good, _ := h.m.stake(sn.pk, op, 20*X)
	h.m.down = true
	h.mustReject(h.registerTx(sn, op, 20*X, 0, nil, good), CodeExternal, "node down")
	h.m.down = false

	// and a validator whose node says no rejects the whole proposal
	raw := h.registerTx(sn, op, 20*X, 0, nil, short)
	pp, _ := h.app.ProcessProposal(context.Background(), &abcitypes.RequestProcessProposal{Txs: [][]byte{raw}, Height: 1})
	if pp.Status != abcitypes.ResponseProcessProposal_REJECT {
		t.Fatal("proposal with a bad proof accepted")
	}
	h.mustOK(h.registerTx(sn, op, 20*X, 0, nil, good))
}

func TestReplayAndForgery(t *testing.T) {
	h := newHarness(t, nil)
	sn := newSnode()
	op := h.address("op")
	proof, _ := h.m.stake(sn.pk, op, 20*X)
	raw := h.registerTx(sn, op, 20*X, 0, nil, proof)

	// signed for another chain
	other := New(cmtlog.NewNopLogger(), h.m)
	other.chainID, other.committed = "llarp-monero-other", h.app.committed.Clone()
	if code, _ := other.check(other.committed.Clone(), raw, false); code != CodeBadTx {
		t.Fatal("cross-chain registration accepted")
	}
	// registration tampered with after signing (operator stake bumped)
	var tx Tx
	json.Unmarshal(raw, &tx)
	var body RegisterBody
	json.Unmarshal(tx.Body, &body)
	body.Registration = []byte(strings.Replace(string(body.Registration), `"operator_amount":20000000000000`, `"operator_amount":30000000000000`, 1))
	tx.Body, _ = json.Marshal(body)
	forged, _ := json.Marshal(tx)
	h.mustReject(forged, CodeBadTx, "signature does not verify")

	h.mustOK(raw)
	// deregister, then try to replay the same proof after the cooldown
	noNonce, _ := KeySignedTx(testChain, TxDeregister, DeregisterBody{SnodePubkey: sn.pk}, sn.priv)
	h.mustReject(noNonce, CodeBadTx, "needs a nonce")
	dereg, _ := KeySignedTx(testChain, TxDeregister, DeregisterBody{SnodePubkey: sn.pk, Nonce: 1}, sn.priv)
	h.mustOK(dereg)
	for i := 0; i < 12; i++ {
		h.block()
	}
	h.mustReject(raw, CodeRejected, "already used")

	// expired registration
	p, _ := PrepareRegistration(testChain, Registration{SnodePubkey: sn.pk, Operator: op, OperatorAmount: 20 * X,
		Reserved: []Reserved{}, Expiry: h.now.Add(-time.Minute).Unix()}, sn.priv)
	proof2, _ := h.m.stake(sn.pk, op, 20*X)
	expired, _ := RegisterTx(p, proof2)
	h.mustReject(expired, CodeRejected, "expired")
}

func TestWithdrawAndCooldown(t *testing.T) {
	h := newHarness(t, nil)
	sn := newSnode()
	op, c1 := h.address("op"), h.address("c1")
	h.register(sn, op, 20*X)
	ki := output{randBytes(32), randBytes(32)}
	proof, _ := h.m.stake(sn.pk, c1, 30*X, ki)
	raw, _ := UnsignedTx(TxContribute, ContributeBody{SnodePubkey: sn.pk, Address: c1, Amount: 30 * X, Proof: proof})
	h.mustOK(raw)
	if h.snode(sn).Status != StatusActive {
		t.Fatal("not active")
	}

	nonce := uint64(7)
	sig := h.m.sign(c1, WithdrawMessage(testChain, sn.pk, c1, nonce))
	w, _ := UnsignedTx(TxWithdraw, WithdrawBody{SnodePubkey: sn.pk, Address: c1, Nonce: nonce, Signature: sig})
	// someone else's signature doesn't count
	bad, _ := UnsignedTx(TxWithdraw, WithdrawBody{SnodePubkey: sn.pk, Address: c1, Nonce: 8, Signature: sig})
	h.mustReject(bad, CodeExternal, "doesn't verify")
	h.mustOK(w)
	if h.snode(sn).Status != StatusPending {
		t.Fatal("still active after withdraw")
	}
	h.mustReject(w, CodeRejected, "doesn't contribute") // replay

	// the operator can't walk away alone
	osig := h.m.sign(op, WithdrawMessage(testChain, sn.pk, op, 1))
	ow, _ := UnsignedTx(TxWithdraw, WithdrawBody{SnodePubkey: sn.pk, Address: op, Nonce: 1, Signature: osig})
	h.mustReject(ow, CodeRejected, "deregister the snode instead")

	// the withdrawn coins cool down for an epoch before backing a stake again
	again, _ := h.m.stake(sn.pk, c1, 30*X, output{randBytes(32), ki.ki})
	re, _ := UnsignedTx(TxContribute, ContributeBody{SnodePubkey: sn.pk, Address: c1, Amount: 30 * X, Proof: again})
	h.mustReject(re, CodeRejected, "cooling down")
	for i := 0; i < 10; i++ {
		h.block()
	}
	h.mustOK(re)
}

func TestStakeSpent(t *testing.T) {
	h := newHarness(t, nil)
	sn := newSnode()
	op, c1 := h.address("op"), h.address("c1")
	opOut, cOut := output{randBytes(32), randBytes(32)}, output{randBytes(32), randBytes(32)}
	opProof, _ := h.m.stake(sn.pk, op, 25*X, opOut)
	h.mustOK(h.registerTx(sn, op, 25*X, 0, nil, opProof))
	cProof, _ := h.m.stake(sn.pk, c1, 25*X, cOut)
	raw, _ := UnsignedTx(TxContribute, ContributeBody{SnodePubkey: sn.pk, Address: c1, Amount: 25 * X, Proof: cProof})
	h.mustOK(raw)

	spend := func(o output, conf uint64) []byte {
		txid := hex.EncodeToString(randBytes(32))
		h.m.txs[txid] = monero.TxInfo{Hash: txid, Found: true, BlockHeight: h.m.height - conf, KeyImages: []string{hex.EncodeToString(o.ki)}}
		tx, _ := UnsignedTx(TxStakeSpent, StakeSpentBody{KeyImage: hex.EncodeToString(o.ki), TxID: txid})
		return tx
	}
	// a claim whose transaction doesn't spend that output
	lie := spend(output{nil, randBytes(32)}, 20)
	var tx Tx
	json.Unmarshal(lie, &tx)
	var b StakeSpentBody
	json.Unmarshal(tx.Body, &b)
	b.KeyImage = hex.EncodeToString(cOut.ki)
	lie, _ = UnsignedTx(TxStakeSpent, b)
	h.mustReject(lie, CodeExternal, "doesn't spend that key image")
	h.mustReject(spend(cOut, 3), CodeExternal, "3 of 10 confirmations")

	h.mustOK(spend(cOut, 20))
	if s := h.snode(sn); s.Status != StatusPending || len(s.Contributions) != 1 {
		t.Fatalf("contribution not ended: %+v", s)
	}
	h.mustOK(spend(opOut, 20))
	if h.snode(sn) != nil {
		t.Fatal("operator stake spent but snode still registered")
	}
	if len(h.app.committed.KeyImages) != 0 {
		t.Fatal("key images left behind")
	}
}

func TestSplit(t *testing.T) {
	sn := &Snode{FeeBps: 1000, Contributions: []Contribution{{Address: "op", Amount: 20 * X}, {Address: "a", Amount: 15 * X}, {Address: "b", Amount: 15 * X}}}
	s := sn.Split()
	// 10 % fee, then 40/30/30 of the remaining 90 %
	want := []uint64{100_000 + 360_000, 270_000, 270_000}
	var sum uint64
	for i, sh := range s {
		if sh.PPM != want[i] {
			t.Fatalf("share %d = %d, want %d", i, sh.PPM, want[i])
		}
		sum += sh.PPM
	}
	if sum != 1_000_000 {
		t.Fatal(sum)
	}
	odd := &Snode{Contributions: []Contribution{{Address: "op", Amount: 1}, {Address: "a", Amount: 1}, {Address: "b", Amount: 1}}}
	sum = 0
	for _, sh := range odd.Split() {
		sum += sh.PPM
	}
	if sum != 1_000_000 {
		t.Fatalf("rounding lost %d ppm", 1_000_000-sum)
	}
}

func TestRoundRobinIsFair(t *testing.T) {
	run := func() ([]byte, map[string]int) {
		h := newHarness(t, func(p *Params) { p.PayeesPerEpoch = 2 })
		var nodes []snodeKey
		for i := 0; i < 5; i++ {
			sn := newSnode()
			nodes = append(nodes, sn)
			h.register(sn, h.address(fmt.Sprint("op", i)), 50*X)
		}
		paid := map[string]int{}
		for e := 0; e < 10; e++ {
			for i := 0; i < 5; i++ {
				h.block()
			}
			for _, pk := range h.app.committed.Payees {
				paid[pk]++
			}
		}
		return h.app.committed.Hash(), paid
	}
	_, paid := run()
	// 10 epochs x 2 payees over 5 snodes: 4 each, exactly
	for pk, n := range paid {
		if n != 4 {
			t.Fatalf("%s… paid %d times", pk[:8], n)
		}
	}
	if len(paid) != 5 {
		t.Fatal(len(paid))
	}
}

func TestAnchor(t *testing.T) {
	h := newHarness(t, nil)
	h.h = 4 // the next block (5) ends an epoch
	pp, err := h.app.PrepareProposal(context.Background(), &abcitypes.RequestPrepareProposal{Height: 5, MaxTxBytes: 1 << 20})
	if err != nil || len(pp.Txs) != 1 {
		t.Fatalf("no anchor proposed: %v %d", err, len(pp.Txs))
	}
	h.block(pp.Txs...)
	if a := h.app.committed.Anchor; a.Height != 990 {
		t.Fatalf("anchor %+v", a)
	}
	// a wrong hash is rejected by every validator
	h.m.height = 1010
	bad, _ := UnsignedTx(TxMoneroAnchor, AnchorBody{Height: 995, Hash: strings.Repeat("ab", 32)})
	h.mustReject(bad, CodeExternal, "here, not")
}

func TestDeregisterAuthority(t *testing.T) {
	h := newHarness(t, nil)
	sn := newSnode()
	op, c1 := h.address("op"), h.address("c1")
	h.register(sn, op, 20*X)
	h.mustOK(h.contributeTx(sn, c1, 10*X))

	// a contributor's wallet can't deregister the snode
	sig := h.m.sign(c1, DeregisterMessage(testChain, sn.pk, 1))
	raw, _ := UnsignedTx(TxDeregister, DeregisterBody{SnodePubkey: sn.pk, Address: c1, Nonce: 1, Signature: sig})
	h.mustReject(raw, CodeRejected, "only the operator's wallet")
	// nor can another snode's key
	other := newSnode()
	forged, _ := KeySignedTx(testChain, TxDeregister, DeregisterBody{SnodePubkey: sn.pk}, other.priv)
	h.mustReject(forged, CodeBadTx, "own key or its operator's wallet")
	// the operator's wallet can
	osig := h.m.sign(op, DeregisterMessage(testChain, sn.pk, 2))
	ok, _ := UnsignedTx(TxDeregister, DeregisterBody{SnodePubkey: sn.pk, Address: op, Nonce: 2, Signature: osig})
	h.mustOK(ok)
	if h.snode(sn) != nil || len(h.app.committed.Cooldown) != 2 {
		t.Fatal("not deregistered, or stakes not cooling down")
	}
}

// A deregister signed by the snode key can't be replayed once the snode registers again.
func TestKeyDeregisterNotReplayable(t *testing.T) {
	h := newHarness(t, nil)
	sn := newSnode()
	h.register(sn, h.address("op"), 20*X)
	dereg, _ := KeySignedTx(testChain, TxDeregister, DeregisterBody{SnodePubkey: sn.pk, Nonce: 7}, sn.priv)
	h.mustOK(dereg)
	h.register(sn, h.address("op2"), 20*X)
	h.mustReject(dereg, CodeRejected, "already used")
	if h.snode(sn) == nil {
		t.Fatal("the replayed deregister took effect")
	}
	again, _ := KeySignedTx(testChain, TxDeregister, DeregisterBody{SnodePubkey: sn.pk, Nonce: 8}, sn.priv)
	h.mustOK(again)
}

func TestPreparedLine(t *testing.T) {
	sn := newSnode()
	p, err := PrepareRegistration(testChain, Registration{SnodePubkey: sn.pk, Operator: makeAddress("stagenet", 0),
		OperatorAmount: 20 * X, Reserved: []Reserved{}, Expiry: 1}, sn.priv)
	if err != nil {
		t.Fatal(err)
	}
	line, _ := p.Line()
	if !strings.HasPrefix(line, PreparedLinePrefix) || strings.ContainsAny(line, " \n") {
		t.Fatalf("not one pasteable line: %q", line)
	}
	back, err := ParsePrepared("  " + line + "\n")
	if err != nil || back.Sig != p.Sig || string(back.Registration) != string(p.Registration) {
		t.Fatalf("round trip: %v", err)
	}
	js, _ := json.Marshal(p)
	if _, err := ParsePrepared(string(js)); err != nil {
		t.Fatal(err)
	}
	if _, err := ParsePrepared(PreparedLinePrefix + "!!"); err == nil {
		t.Fatal("garbage accepted")
	}
}

// ---------------------------------------------------------------- M4: committee

func (h *harness) join(sn snodeKey) []byte {
	raw, _ := KeySignedTx(testChain, TxValidatorJoin, ValidatorJoinBody{SnodePubkey: sn.pk, Epoch: h.app.committed.Epoch}, sn.priv)
	return raw
}

func (h *harness) toEpochEnd() {
	for h.h%h.app.committed.Params.EpochBlocks != h.app.committed.Params.EpochBlocks-1 {
		h.block()
	}
	h.block()
}

func updatePower(us []abcitypes.ValidatorUpdate, pk string) (int64, bool) {
	for _, u := range us {
		if hex.EncodeToString(u.PubKey.GetEd25519()) == pk {
			return u.Power, true
		}
	}
	return 0, false
}

func TestCommitteeTakesOverFromGenesis(t *testing.T) {
	g := newSnode()
	h := newHarness(t, nil, g)
	if h.app.committed.Validators[g.pk] != 10 {
		t.Fatal("genesis validator not recorded")
	}
	var nodes []snodeKey
	for i := 0; i < 4; i++ {
		sn := newSnode()
		nodes = append(nodes, sn)
		h.register(sn, h.address(fmt.Sprint("op", i)), 50*X)
	}
	// joining needs an active snode, signed by its own key
	pending := newSnode()
	h.register(pending, h.address("p"), 20*X)
	h.mustReject(h.join(pending), CodeRejected, "only active")
	forged, _ := KeySignedTx(testChain, TxValidatorJoin, ValidatorJoinBody{SnodePubkey: nodes[0].pk, Epoch: h.app.committed.Epoch}, pending.priv)
	h.mustReject(forged, CodeBadTx, "own key")

	// three joined: fewer than min_validators (4), so genesis stays in
	for _, sn := range nodes[:3] {
		h.mustOK(h.join(sn))
	}
	h.mustReject(h.join(nodes[0]), CodeRejected, "already joined")
	h.toEpochEnd()
	v := h.app.committed.Validators
	if len(v) != 4 || v[g.pk] != 10 || v[nodes[0].pk] != 50 {
		t.Fatalf("bootstrap committee wrong: %v", v)
	}
	// the fourth joins: snodes take over, genesis leaves
	h.mustOK(h.join(nodes[3]))
	h.updates = nil
	h.toEpochEnd()
	v = h.app.committed.Validators
	if len(v) != 4 || v[g.pk] != 0 {
		t.Fatalf("snodes didn't take over: %v", v)
	}
	if p, ok := updatePower(h.updates, g.pk); !ok || p != 0 {
		t.Fatal("CometBFT wasn't told to remove the genesis validator")
	}
	if p, _ := updatePower(h.updates, nodes[3].pk); p != 50 {
		t.Fatal("CometBFT wasn't told to add the fourth snode")
	}
}

func TestAbsentValidatorLeavesAndRejoins(t *testing.T) {
	g := newSnode()
	h := newHarness(t, nil, g)
	var nodes []snodeKey
	for i := 0; i < 4; i++ {
		sn := newSnode()
		nodes = append(nodes, sn)
		h.register(sn, h.address(fmt.Sprint("op", i)), 50*X)
		h.mustOK(h.join(sn))
	}
	h.toEpochEnd()
	h.toEpochEnd()
	if len(h.app.committed.Validators) != 4 {
		t.Fatalf("committee: %v", h.app.committed.Validators)
	}
	// node 3 goes down for a whole epoch
	h.signers = []string{nodes[0].pk, nodes[1].pk, nodes[2].pk}
	h.toEpochEnd()
	if h.snode(nodes[3]).Validator {
		t.Fatal("absent validator still flagged")
	}
	// three left is under min_validators, so the genesis validator steps back in: the
	// chain is never left without enough validators
	v := h.app.committed.Validators
	if _, ok := v[nodes[3].pk]; ok || v[g.pk] != 10 || len(v) != 4 {
		t.Fatalf("after dropping node 3: %v", v)
	}
	// an old join can't be replayed to pull it back in while it's still down
	old, _ := KeySignedTx(testChain, TxValidatorJoin, ValidatorJoinBody{SnodePubkey: nodes[3].pk, Epoch: 1}, nodes[3].priv)
	h.mustReject(old, CodeRejected, "this join is for epoch 1")
	// it comes back and joins again
	h.signers = nil
	h.mustOK(h.join(nodes[3]))
	h.toEpochEnd()
	if v := h.app.committed.Validators; v[nodes[3].pk] != 50 || v[g.pk] != 0 {
		t.Fatalf("after rejoining: %v", v)
	}
}

func TestCommitteeSampleIsBoundedAndWeighted(t *testing.T) {
	h := newHarness(t, func(p *Params) { p.MinValidators = 2; p.MaxValidators = 3 })
	var nodes []snodeKey
	for i := 0; i < 6; i++ {
		sn := newSnode()
		nodes = append(nodes, sn)
		h.register(sn, h.address(fmt.Sprint("op", i)), 50*X)
		h.mustOK(h.join(sn))
	}
	h.toEpochEnd()
	if n := len(h.app.committed.Validators); n != 3 {
		t.Fatalf("committee of %d, want 3", n)
	}
	// same state, same answer (every validator computes this independently)
	a, b := h.app.committed.Clone().nextValidators(), h.app.committed.Clone().nextValidators()
	if fmt.Sprint(a) != fmt.Sprint(b) {
		t.Fatal("committee selection isn't deterministic")
	}
}

func TestSpendWatcherReportsSpentStake(t *testing.T) {
	h := newHarness(t, nil)
	sn := newSnode()
	op := h.address("op")
	out := output{randBytes(32), randBytes(32)}
	proof, _ := h.m.stake(sn.pk, op, 50*X, out)
	h.mustOK(h.registerTx(sn, op, 50*X, 0, nil, proof))

	// the operator spends the staked output in Monero block 1005
	spend := hex.EncodeToString(randBytes(32))
	h.m.txs[spend] = monero.TxInfo{Hash: spend, Found: true, BlockHeight: 1005, KeyImages: []string{hex.EncodeToString(out.ki)}}
	h.m.blocks[1005] = []string{spend}
	h.m.height = 1006
	for i := 0; i < 3; i++ { // catch up, a batch per round
		if err := h.app.watcher.scan(); err != nil {
			t.Fatal(err)
		}
	}
	// not deep enough yet: the proposer leaves it out
	pp, _ := h.app.PrepareProposal(context.Background(), &abcitypes.RequestPrepareProposal{Height: h.h + 1, MaxTxBytes: 1 << 20})
	if len(pp.Txs) != 0 {
		t.Fatal("evidence proposed before 10 confirmations")
	}
	h.m.height = 1020
	pp, _ = h.app.PrepareProposal(context.Background(), &abcitypes.RequestPrepareProposal{Height: h.h + 1, MaxTxBytes: 1 << 20})
	if len(pp.Txs) != 1 {
		t.Fatalf("proposal has %d txs, want the stake_spent evidence", len(pp.Txs))
	}
	if r := h.block(pp.Txs...)[0]; r.Code != CodeOK {
		t.Fatal(r.Log)
	}
	if h.snode(sn) != nil {
		t.Fatal("snode still registered after its operator stake was spent")
	}
	// nothing left to report
	pp, _ = h.app.PrepareProposal(context.Background(), &abcitypes.RequestPrepareProposal{Height: h.h + 1, MaxTxBytes: 1 << 20})
	if len(pp.Txs) != 0 {
		t.Fatal("evidence proposed twice")
	}
}

func TestWhitelistText(t *testing.T) {
	h := newHarness(t, nil)
	a, b := newSnode(), newSnode()
	h.register(a, h.address("a"), 50*X)
	h.register(b, h.address("b"), 20*X)
	text := WhitelistText(h.app.committed)
	if !strings.Contains(text, "\nactive "+a.pk+"\n") || !strings.Contains(text, "\npending "+b.pk+"\n") {
		t.Fatalf("whitelist:\n%s", text)
	}
	if strings.Contains(text, "gateway ") {
		t.Fatalf("no snode has a lease key yet:\n%s", text)
	}
	// G3: an active snode with a lease key is a mining gateway
	h.app.committed.Snodes[a.pk].LeaseKey = "ab"
	h.app.committed.Snodes[b.pk].LeaseKey = "cd" // pending: not a gateway
	text = WhitelistText(h.app.committed)
	if !strings.HasSuffix(text, "\ngateway "+a.pk+"\n") || strings.Contains(text, "gateway "+b.pk) {
		t.Fatalf("whitelist:\n%s", text)
	}
	// llarpd skips comment lines; everything else is "<kind> <64 hex>"
	for _, line := range strings.Split(strings.TrimSpace(text), "\n")[1:] {
		f := strings.Fields(line)
		if len(f) != 2 || !hex32RE.MatchString(f[1]) {
			t.Fatalf("bad line %q", line)
		}
	}
}

// ---------------------------------------------------------------- M7: payments

// payment makes a confirmed Monero transaction paying outs, with a tx proof per output
// for (snode, epoch), and returns the payment_proof transaction.
func (h *harness) payment(snode string, epoch int64, txHeight uint64, outs []PaidOutput) ([]byte, string) {
	txid := hex.EncodeToString(randBytes(32))
	h.m.txs[txid] = monero.TxInfo{Hash: txid, Found: true, BlockHeight: txHeight}
	return h.paymentFor(txid, snode, epoch, txHeight, outs), txid
}

func (h *harness) paymentFor(txid, snode string, epoch int64, txHeight uint64, outs []PaidOutput) []byte {
	body := PaymentProofBody{SnodePubkey: snode, Epoch: epoch, TxID: txid, TxHeight: txHeight}
	for _, o := range outs {
		proof := "OutProofV2" + hex.EncodeToString(randBytes(16))
		h.m.txProofs[proof] = fakeTxProof{txid, o.Address, PaymentMessage(testChain, snode, epoch), o.Amount}
		body.Outputs = append(body.Outputs, PaymentOutput{Address: o.Address, Amount: o.Amount, Proof: proof})
	}
	raw, _ := UnsignedTx(TxPaymentProof, body)
	return raw
}

func TestPayAmountsAndCredit(t *testing.T) {
	split := []Share{{"op", 460_000}, {"a", 270_000}, {"b", 270_000}}
	outs := PayAmounts(split, 1*X+1)
	var sum uint64
	for _, o := range outs {
		sum += o.Amount
	}
	if sum != 1*X+1 || outs[1].Amount != 270_000_000_000 || outs[0].Amount != 460_000_000_001 {
		t.Fatalf("%+v", outs)
	}
	if c, err := Credit(split, outs); err != nil || c != 1*X {
		t.Fatalf("credit %d %v", c, err) // rounding loses at most a piconero or so
	}
	// overpaying the operator earns nothing; underpaying a contributor lowers the credit
	over := append([]PaidOutput{}, outs...)
	over[0].Amount *= 3
	if c, _ := Credit(split, over); c != 1*X {
		t.Fatalf("overpay credited %d", c)
	}
	under := append([]PaidOutput{}, outs...)
	under[2].Amount /= 2
	if c, _ := Credit(split, under); c != X/2 {
		t.Fatalf("underpay credited %d", c)
	}
	if _, err := Credit(split, outs[:2]); err == nil {
		t.Fatal("a missing contributor was accepted")
	}
	if _, err := Credit(split, append(outs, PaidOutput{"stranger", 5})); err == nil {
		t.Fatal("a stranger was accepted")
	}
}

func TestPaymentProof(t *testing.T) {
	h := newHarness(t, func(p *Params) { p.PayeesPerEpoch = 1; p.PaymentWindowEpochs = 3 })
	sn, other := newSnode(), newSnode()
	op, friend := h.address("op"), h.address("friend")
	proof, _ := h.m.stake(sn.pk, op, 20*X)
	h.mustOK(h.registerTx(sn, op, 20*X, 1000, nil, proof))
	h.mustOK(h.contributeTx(sn, friend, 30*X))
	h.toEpochEnd()
	st := h.app.committed
	if st.Epoch != 1 || len(st.Schedule) != 1 || st.Schedule[0].Payees[0].Snode != sn.pk {
		t.Fatalf("schedule %+v", st.Schedule)
	}
	split := st.Schedule[0].Payees[0].Split
	outs := PayAmounts(split, 2*X)

	// not yet 10 confirmations deep
	early, _ := h.payment(sn.pk, 1, 995, outs)
	h.mustReject(early, CodeExternal, "confirmations")

	raw, txid := h.payment(sn.pk, 1, 900, outs)
	h.mustOK(raw)
	st = h.app.committed
	if st.Schedule[0].Payees[0].Paid != 2*X || st.Rewards[op] != outs[0].Amount || st.Rewards[friend] != outs[1].Amount {
		t.Fatalf("paid %d, rewards %v", st.Schedule[0].Payees[0].Paid, st.Rewards)
	}
	// 10 % fee, then 40/60: the friend gets 54 %
	if outs[1].Amount != 1_080_000_000_000 {
		t.Fatal(outs[1].Amount)
	}
	// the same outputs can't be claimed twice, even with fresh proofs or another epoch
	h.mustReject(h.paymentFor(txid, sn.pk, 1, 900, outs), CodeRejected, "already claimed")

	// a proof must match what the output really received
	lie, _ := h.payment(sn.pk, 1, 900, outs)
	var body struct {
		Type string           `json:"type"`
		Body PaymentProofBody `json:"body"`
	}
	json.Unmarshal(lie, &body)
	body.Body.Outputs[1].Amount *= 2
	lie, _ = UnsignedTx(TxPaymentProof, body.Body)
	h.mustReject(lie, CodeExternal, "received")

	// a wrong height for the transaction
	wrong, _ := h.payment(sn.pk, 1, 900, outs)
	json.Unmarshal(wrong, &body)
	body.Body.TxHeight = 901
	wrong, _ = UnsignedTx(TxPaymentProof, body.Body)
	h.mustReject(wrong, CodeExternal, "in block 900")

	// not a payee; a contributor left out
	notPayee, _ := h.payment(other.pk, 1, 900, outs)
	h.mustReject(notPayee, CodeRejected, "isn't a payee")
	partial, _ := h.payment(sn.pk, 1, 900, outs[:1])
	h.mustReject(partial, CodeRejected, "isn't paid")

	// the reward query
	res, _ := h.app.Query(context.Background(), &abcitypes.RequestQuery{Path: "/rewards/" + friend})
	var r struct {
		Total  uint64           `json:"total"`
		Recent []map[string]any `json:"recent"`
	}
	json.Unmarshal(res.Value, &r)
	if r.Total != outs[1].Amount || len(r.Recent) != 1 || r.Recent[0]["txid"] != txid {
		t.Fatalf("%s", res.Value)
	}

	// the epoch's payment window closes after 3 epochs
	for i := 0; i < 3; i++ {
		h.toEpochEnd()
	}
	late, _ := h.payment(sn.pk, 1, 900, outs)
	h.mustReject(late, CodeRejected, "isn't open")
	if n := len(h.app.committed.Schedule); n != 3 {
		t.Fatalf("schedule keeps %d epochs", n)
	}
}
