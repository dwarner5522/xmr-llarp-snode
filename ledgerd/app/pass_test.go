package app

import (
	"bytes"
	"encoding/json"
	"os"
	"strings"
	"testing"

	abcitypes "github.com/cometbft/cometbft/abci/types"
)

func TestPassClaim(t *testing.T) {
	h := newHarness(t, nil)
	gw, other, pending := newSnode(), newSnode(), newSnode()
	claim := func(s, signer snodeKey, txid, session string) []byte {
		raw, _ := KeySignedTx(testChain, TxPassClaim, PassClaimBody{SnodePubkey: s.pk, TxID: txid, Session: session}, signer.priv)
		return raw
	}
	tx1, tx2, s1, s2 := strings.Repeat("a1", 32), strings.Repeat("a2", 32), strings.Repeat("b1", 32), strings.Repeat("b2", 32)
	h.mustReject(claim(gw, gw, tx1, s1), CodeRejected, "only active snodes")
	h.register(gw, h.address("op"), 50*X)
	h.register(other, h.address("op2"), 50*X)
	h.register(pending, h.address("op3"), 20*X)
	h.mustReject(claim(gw, gw, tx1, s1), CodeRejected, "no lease key")
	key := "c" + strings.Repeat("0", 510) + "1"
	cfg, _ := KeySignedTx(testChain, TxLeaseConfig, LeaseConfigBody{SnodePubkey: gw.pk, LeaseKey: key, Nonce: 1}, gw.priv)
	h.mustOK(cfg)
	h.mustReject(claim(pending, pending, tx1, s1), CodeRejected, "only active snodes")
	h.mustReject(claim(gw, other, tx1, s1), CodeBadTx, "signed by the snode's own key")
	h.mustReject(claim(gw, gw, "xyz", s1), CodeBadTx, "txid and session")
	if b, _ := json.Marshal(h.app.committed); bytes.Contains(b, []byte("pass")) {
		t.Fatal("the state mentions passes before the first claim: old ledgers would get other app hashes")
	}
	h.mustOK(claim(gw, gw, tx1, s1))
	h.mustReject(claim(gw, gw, tx1, s2), CodeRejected, "already paid") // one payment, one session
	h.mustReject(claim(gw, gw, tx1, s1), CodeRejected, "already paid")
	h.mustOK(claim(gw, gw, tx2, s2))

	res, err := h.app.Query(nil, &abcitypes.RequestQuery{Path: "/pass/" + tx1})
	var c PassClaim
	if err != nil || res.Code != CodeOK || json.Unmarshal(res.Value, &c) != nil || c.Session != s1 || c.Gateway != gw.pk {
		t.Fatalf("/pass: %v %v %+v", err, res, c)
	}
	if res, _ = h.app.Query(nil, &abcitypes.RequestQuery{Path: "/pass/" + s1}); res.Code == CodeOK {
		t.Fatal("found a pass for an unknown transaction")
	}
	res, _ = h.app.Query(nil, &abcitypes.RequestQuery{Path: "/leases"})
	if !bytes.Contains(res.Value, []byte(`"pass_price":10000000000`)) {
		t.Fatalf("/leases = %s", res.Value)
	}
}

// LEDGER_STATE=<file with a running ledger's /state answer>: this version must encode
// it byte for byte as the version that wrote it did, or the app hashes would differ.
func TestStateFromRunningLedger(t *testing.T) {
	path := os.Getenv("LEDGER_STATE")
	if path == "" {
		t.Skip("LEDGER_STATE isn't set")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	st := NewState(Params{})
	if err := json.Unmarshal(raw, st); err != nil {
		t.Fatal(err)
	}
	if b, _ := json.Marshal(st); !bytes.Equal(b, raw) {
		t.Fatalf("encodes differently:\n%s\n%s", raw, b)
	}
}
