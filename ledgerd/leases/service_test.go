package leases

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/dwarner5522/xmr-llarp-snode/ledgerd/app"
)

type fixture struct {
	ChainID  string    `json:"chain_id"`
	LeaseKey string    `json:"lease_key"`
	Lease    app.Lease `json:"lease"`
}

func load(t *testing.T) fixture {
	var f fixture
	raw, err := os.ReadFile("../app/testdata/python_lease.json")
	if err != nil || json.Unmarshal(raw, &f) != nil {
		t.Fatal("fixture", err)
	}
	return f
}

type node struct {
	svc    *Service
	gossip *httptest.Server
	pk     string
}

// three active snodes: a gateway (no lease service here) and two entry points that
// gossip to each other
func network(t *testing.T, f fixture, now time.Time) (a, b *node, gateway string) {
	gw, _, _ := ed25519.GenerateKey(rand.Reader)
	gateway = hex.EncodeToString(gw)
	nodes := []*node{{}, {}}
	snodes := []map[string]string{{"snode": gateway, "lease_key": f.LeaseKey}}
	for _, n := range nodes {
		_, priv, _ := ed25519.GenerateKey(rand.Reader)
		n.pk = hex.EncodeToString(priv.Public().(ed25519.PublicKey))
		n.svc = New(priv, nil)
		n.svc.Now = func() time.Time { return now }
		n.gossip = httptest.NewServer(n.svc.GossipHandler())
		t.Cleanup(n.gossip.Close)
		snodes = append(snodes, map[string]string{"snode": n.pk, "gossip": strings.TrimPrefix(n.gossip.URL, "http://")})
	}
	view, _ := json.Marshal(map[string]any{"chain_id": f.ChainID, "min_hashrate": 500, "lease_seconds": 120, "pseudo_share_seconds": 10, "snodes": snodes})
	for _, n := range nodes {
		n.svc.Query = func(string) ([]byte, error) { return view, nil }
		if err := n.svc.Refresh(); err != nil {
			t.Fatal(err)
		}
	}
	return nodes[0], nodes[1], gateway
}

func waitFor(t *testing.T, cond func() bool) {
	for i := 0; i < 200 && !cond(); i++ {
		time.Sleep(10 * time.Millisecond)
	}
	if !cond() {
		t.Fatal("timed out")
	}
}

func TestDoubleUseRefusedAtSecondSnode(t *testing.T) {
	f := load(t)
	a, b, gw := network(t, f, time.Unix(f.Lease.Expiry-100, 0))
	l := f.Lease
	l.Gateway = gw
	if r := a.svc.Check(l); !r.OK {
		t.Fatalf("first use refused: %s", r.Reason)
	}
	if r := a.svc.Check(l); !r.OK { // the same client renewing its path at the same snode
		t.Fatalf("re-check at the same snode refused: %s", r.Reason)
	}
	waitFor(t, func() bool { return b.svc.Status()["stats"].(map[string]int)["gossip_in"] == 1 })
	if r := b.svc.Check(l); r.OK || !strings.Contains(r.Reason, "in use at another snode") {
		t.Fatalf("second snode: %+v", r)
	}
	// forged or altered leases
	bad := l
	bad.Sig = strings.Repeat("0", len(l.Sig))
	if r := b.svc.Check(bad); r.OK {
		t.Fatal("a forged lease was accepted")
	}
	bad = l
	bad.Gateway = a.pk // an active snode without a lease key
	if r := b.svc.Check(bad); r.OK || !strings.Contains(r.Reason, "no lease key") {
		t.Fatalf("wrong gateway: %+v", r)
	}
}

func TestSimultaneousUseEarlierClaimWins(t *testing.T) {
	f := load(t)
	now := time.Unix(f.Lease.Expiry-100, 0)
	a, b, gw := network(t, f, now)
	l := f.Lease
	l.Gateway = gw
	// b's clock is a little ahead, so a's claim is the earlier one; both accept at first
	b.svc.Now = func() time.Time { return now.Add(200 * time.Millisecond) }
	for _, n := range []*node{a, b} { // gossip takes a while to arrive
		n.svc.HTTP = &http.Client{Transport: slow{}}
	}
	ra, rb := a.svc.Check(l), b.svc.Check(l)
	if !ra.OK || !rb.OK {
		t.Fatalf("before gossip both accept: %+v %+v", ra, rb)
	}
	waitFor(t, func() bool {
		return a.svc.Status()["stats"].(map[string]int)["gossip_in"] == 1 && b.svc.Status()["stats"].(map[string]int)["gossip_in"] == 1
	})
	if r := a.svc.Check(l); !r.OK {
		t.Fatalf("the earlier claim lost: %s", r.Reason)
	}
	if r := b.svc.Check(l); r.OK {
		t.Fatal("the later claim still accepted after gossip")
	}
}

func TestGossipOnlyFromActiveSnodes(t *testing.T) {
	f := load(t)
	now := time.Unix(f.Lease.Expiry-100, 0)
	a, _, _ := network(t, f, now)
	_, outsider, _ := ed25519.GenerateKey(rand.Reader)
	c := app.LeaseClaim{ID: strings.Repeat("ab", 32), Expiry: f.Lease.Expiry, Time: now.UnixMilli()}
	app.SignClaim(f.ChainID, &c, outsider)
	if err := a.svc.Receive(c); err == nil {
		t.Fatal("accepted a claim from a snode that isn't active")
	}
	c.Entry = a.pk // claims to be a, but signed by the outsider
	if err := a.svc.Receive(c); err == nil {
		t.Fatal("accepted a claim with a bad signature")
	}
}

type slow struct{}

func (slow) RoundTrip(r *http.Request) (*http.Response, error) {
	time.Sleep(100 * time.Millisecond)
	return http.DefaultTransport.RoundTrip(r)
}
