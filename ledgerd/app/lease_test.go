package app

import (
	"encoding/hex"
	"encoding/json"
	"math/big"
	"os"
	"strings"
	"testing"

	abcitypes "github.com/cometbft/cometbft/abci/types"
)

func hexInt(t *testing.T, s string) *big.Int {
	n, ok := new(big.Int).SetString(s, 16)
	if !ok {
		t.Fatalf("bad hex %q", s)
	}
	return n
}

func unhex(t *testing.T, s string) []byte {
	b, err := hex.DecodeString(s)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// The draft's own test vectors (draft-irtf-cfrg-partially-blind-rsa-02, Appendix B).
func TestPBRSAVectors(t *testing.T) {
	var f struct {
		Vectors []map[string]string `json:"vectors"`
	}
	raw, err := os.ReadFile("testdata/pbrsa_vectors.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &f); err != nil || len(f.Vectors) != 4 {
		t.Fatalf("vectors: %v", err)
	}
	for i, v := range f.Vectors {
		n, msg, info, sig := hexInt(t, v["n"]), unhex(t, v["msg"]), unhex(t, v["info"]), unhex(t, v["sig"])
		if DeriveExponent(n, info).Cmp(hexInt(t, v["eprime"])) != 0 {
			t.Fatalf("vector %d: eprime differs", i+1)
		}
		if !PBRSAVerify(n, msg, info, sig) {
			t.Fatalf("vector %d: signature doesn't verify", i+1)
		}
		if PBRSAVerify(n, msg, append(info, 'x'), sig) || PBRSAVerify(n, append(msg, 'x'), info, sig) {
			t.Fatalf("vector %d: verifies under the wrong metadata or message", i+1)
		}
		sig[10] ^= 1
		if PBRSAVerify(n, msg, info, sig) {
			t.Fatalf("vector %d: a corrupted signature verifies", i+1)
		}
	}
}

// A lease made by xmrsnode/blindrsa.py (blind, sign, finalize) verifies here.
func TestLeaseFromPython(t *testing.T) {
	var f struct {
		ChainID  string `json:"chain_id"`
		LeaseKey string `json:"lease_key"`
		Lease    Lease  `json:"lease"`
	}
	raw, _ := os.ReadFile("testdata/python_lease.json")
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	key, err := ParseLeaseKey(f.LeaseKey)
	if err != nil {
		t.Fatal(err)
	}
	p := DefaultParams // 120 s leases: 60 s periods
	exp := f.Lease.Expiry
	for _, c := range []struct {
		now  int64
		want string
	}{
		{exp - 100, ""},
		{exp - 1, ""},
		{exp, "expired"},
		{exp - 2*60 - LeaseSkew - 1, "too far ahead"},
	} {
		err := VerifyLease(f.ChainID, p, key, f.Lease, c.now)
		if (err == nil) != (c.want == "") || (err != nil && !strings.Contains(err.Error(), c.want)) {
			t.Fatalf("now=exp%+d: got %v, want %q", c.now-exp, err, c.want)
		}
	}
	if VerifyLease("other-chain", p, key, f.Lease, exp-100) == nil {
		t.Fatal("a lease verified on another chain")
	}
	moved := f.Lease
	moved.Expiry += 60 // a later expiry: a different exponent, so the signature fails
	if err := VerifyLease(f.ChainID, p, key, moved, exp-30); err == nil || !strings.Contains(err.Error(), "doesn't verify") {
		t.Fatalf("an extended lease: %v", err)
	}
}

func TestLeaseKeyFormat(t *testing.T) {
	good := "c" + strings.Repeat("0", 510) + "1"
	if _, err := ParseLeaseKey(good); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{"", "abcd", strings.Repeat("0", 512), "c" + strings.Repeat("0", 511), strings.ToUpper(good), good + "00"} {
		if _, err := ParseLeaseKey(bad); err == nil {
			t.Fatalf("accepted %q…", bad[:min(len(bad), 8)])
		}
	}
}

func TestLeaseConfig(t *testing.T) {
	h := newHarness(t, nil)
	sn, other := newSnode(), newSnode()
	key := "c" + strings.Repeat("0", 510) + "1"
	cfg := func(s snodeKey, signer snodeKey, nonce uint64, lk, gossip string) []byte {
		raw, _ := KeySignedTx(testChain, TxLeaseConfig, LeaseConfigBody{SnodePubkey: s.pk, LeaseKey: lk, Gossip: gossip, Nonce: nonce}, signer.priv)
		return raw
	}
	h.mustReject(cfg(sn, sn, 1, key, "1.2.3.4:3346"), CodeRejected, "unknown snode")
	h.register(sn, h.address("op"), 50*X)
	h.register(other, h.address("op2"), 50*X)
	h.mustReject(cfg(sn, other, 1, key, ""), CodeBadTx, "signed by the snode's own key")
	h.mustReject(cfg(sn, sn, 1, "abcd", ""), CodeBadTx, "lease_key")
	h.mustReject(cfg(sn, sn, 1, "", "nohost"), CodeBadTx, "host:port")
	h.mustReject(cfg(sn, sn, 0, key, ""), CodeBadTx, "nonce")
	first := cfg(sn, sn, 5, key, "1.2.3.4:3346")
	h.mustOK(first)
	if s := h.snode(sn); s.LeaseKey != key || s.Gossip != "1.2.3.4:3346" {
		t.Fatalf("not applied: %+v", s)
	}
	h.mustReject(first, CodeRejected, "newer lease_config")                  // replay
	h.mustReject(cfg(sn, sn, 4, "", ""), CodeRejected, "newer lease_config") // older
	h.mustReject(cfg(other, other, 1, key, ""), CodeRejected, "another snode already uses")
	h.mustOK(cfg(sn, sn, 6, "", "5.6.7.8:1"))

	res, err := h.app.Query(nil, &abcitypes.RequestQuery{Path: "/leases"})
	if err != nil || res.Code != CodeOK {
		t.Fatalf("query: %v %v", err, res)
	}
	var q struct {
		ChainID      string `json:"chain_id"`
		LeaseSeconds int64  `json:"lease_seconds"`
		MinHashrate  uint64 `json:"min_hashrate"`
		Snodes       []struct{ Snode, LeaseKey, Gossip string }
	}
	json.Unmarshal(res.Value, &q)
	if q.ChainID != testChain || q.LeaseSeconds != 120 || q.MinHashrate != 500 || len(q.Snodes) != 2 {
		t.Fatalf("/leases = %s", res.Value)
	}
}
