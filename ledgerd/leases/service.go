// Package leases is a snode's lease service (milestone G2): it checks the access leases
// clients present at this snode, and shares with the other snodes, by gossip, which
// leases are in use where, so a lease used at two entry points is refused at the second.
//
// Two HTTP listeners:
//
//	local (127.0.0.1)  POST /check {"lease": {...}}  -> {"ok", "id", "expiry", "reason"}
//	                   GET  /status
//	public             POST /gossip <LeaseClaim>      (from other snodes)
//
// The patched llarpd (G3) calls /check when a client builds or renews a path.
package leases

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"math/big"
	"net/http"
	"sync"
	"time"

	"github.com/dwarner5522/xmr-llarp-snode/ledgerd/app"
)

const maxBody = 64 << 10

// View is what the service needs from the ledger (/leases).
type View struct {
	ChainID string
	Params  app.Params
	Snodes  map[string]Peer // active snodes
}

type Peer struct {
	LeaseKey *big.Int // nil: not a gateway
	Gossip   string
}

// ParseView decodes the ledger's /leases answer.
func ParseView(raw []byte) (*View, error) {
	var q struct {
		ChainID            string `json:"chain_id"`
		MinHashrate        uint64 `json:"min_hashrate"`
		LeaseSeconds       int64  `json:"lease_seconds"`
		PseudoShareSeconds int64  `json:"pseudo_share_seconds"`
		Snodes             []struct {
			Snode    string `json:"snode"`
			LeaseKey string `json:"lease_key"`
			Gossip   string `json:"gossip"`
		} `json:"snodes"`
	}
	if err := json.Unmarshal(raw, &q); err != nil {
		return nil, err
	}
	if q.ChainID == "" || q.LeaseSeconds < 2 {
		return nil, errors.New("the ledger's /leases answer is incomplete")
	}
	v := &View{ChainID: q.ChainID, Snodes: map[string]Peer{}}
	v.Params.MinHashrate, v.Params.LeaseSeconds, v.Params.PseudoShareSeconds = q.MinHashrate, q.LeaseSeconds, q.PseudoShareSeconds
	for _, s := range q.Snodes {
		p := Peer{Gossip: s.Gossip}
		if s.LeaseKey != "" {
			if k, err := app.ParseLeaseKey(s.LeaseKey); err == nil {
				p.LeaseKey = k
			}
		}
		v.Snodes[s.Snode] = p
	}
	return v, nil
}

type Service struct {
	Self  string
	priv  ed25519.PrivateKey
	Query func(path string) ([]byte, error) // a ledger ABCI query
	Now   func() time.Time
	HTTP  *http.Client
	Log   func(format string, v ...any)

	mu     sync.Mutex
	view   *View
	claims map[string]app.LeaseClaim // lease id -> the winning claim known here
	stats  map[string]int
}

func New(priv ed25519.PrivateKey, query func(string) ([]byte, error)) *Service {
	return &Service{
		Self: hex.EncodeToString(priv.Public().(ed25519.PublicKey)), priv: priv, Query: query,
		Now: time.Now, HTTP: &http.Client{Timeout: 3 * time.Second}, Log: func(string, ...any) {},
		claims: map[string]app.LeaseClaim{}, stats: map[string]int{},
	}
}

// Refresh reloads the ledger view and drops expired claims.
func (s *Service) Refresh() error {
	raw, err := s.Query("/leases")
	if err != nil {
		return err
	}
	v, err := ParseView(raw)
	if err != nil {
		return err
	}
	now := s.Now().Unix()
	s.mu.Lock()
	defer s.mu.Unlock()
	s.view = v
	for id, c := range s.claims {
		if c.Expiry+app.LeaseSkew < now {
			delete(s.claims, id)
		}
	}
	return nil
}

func (s *Service) Run(ctx context.Context, every time.Duration) {
	t := time.NewTicker(every)
	defer t.Stop()
	for {
		if err := s.Refresh(); err != nil {
			s.Log("ledger: %v", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

type CheckResult struct {
	OK     bool   `json:"ok"`
	ID     string `json:"id,omitempty"`
	Expiry int64  `json:"expiry,omitempty"`
	Reason string `json:"reason,omitempty"`
}

// Check: may the client that presented l use this snode? A valid lease not in use at
// another snode is claimed here and the claim gossiped.
func (s *Service) Check(l app.Lease) CheckResult {
	now := s.Now()
	s.mu.Lock()
	v := s.view
	if v == nil {
		s.mu.Unlock()
		return CheckResult{Reason: "the lease service hasn't read the ledger yet"}
	}
	peer, ok := v.Snodes[l.Gateway]
	switch {
	case !ok:
		s.mu.Unlock()
		return s.refuse("the issuing gateway isn't an active snode")
	case peer.LeaseKey == nil:
		s.mu.Unlock()
		return s.refuse("the issuing snode has no lease key")
	}
	s.mu.Unlock()
	// the RSA check runs outside the lock
	if err := app.VerifyLease(v.ChainID, v.Params, peer.LeaseKey, l, now.Unix()); err != nil {
		return s.refuse(err.Error())
	}
	id := l.ID()
	s.mu.Lock()
	c, seen := s.claims[id]
	if seen && c.Entry != s.Self {
		s.mu.Unlock()
		return s.refuse("this lease is in use at another snode")
	}
	if !seen {
		c = app.LeaseClaim{ID: id, Expiry: l.Expiry, Time: now.UnixMilli()}
		app.SignClaim(v.ChainID, &c, s.priv)
		s.claims[id] = c
		s.stats["claimed"]++
	}
	s.stats["accepted"]++
	s.mu.Unlock()
	if !seen {
		go s.gossip(v, c)
	}
	return CheckResult{OK: true, ID: id, Expiry: l.Expiry}
}

func (s *Service) refuse(reason string) CheckResult {
	s.mu.Lock()
	s.stats["refused"]++
	s.mu.Unlock()
	return CheckResult{Reason: reason}
}

// gossip sends a claim to every other active snode with a gossip address. (Direct
// fan-out: fine for the network's size now; an epidemic relay can replace it later.)
func (s *Service) gossip(v *View, c app.LeaseClaim) {
	body, _ := json.Marshal(c)
	for pk, p := range v.Snodes {
		if pk == s.Self || p.Gossip == "" {
			continue
		}
		go func(addr string) {
			resp, err := s.HTTP.Post("http://"+addr+"/gossip", "application/json", bytes.NewReader(body))
			if err != nil {
				s.Log("gossip to %s: %v", addr, err)
				return
			}
			io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
		}(p.Gossip)
	}
}

// Receive takes a claim from another snode. It must be signed by an active snode; the
// winning claim for a lease is kept.
func (s *Service) Receive(c app.LeaseClaim) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.view == nil {
		return errors.New("not ready")
	}
	if _, ok := s.view.Snodes[c.Entry]; !ok {
		return errors.New("the claim isn't from an active snode")
	}
	if c.Expiry+app.LeaseSkew < s.Now().Unix() {
		return nil // stale: nothing to do
	}
	if c.Expiry > s.Now().Unix()+s.view.Params.LeaseSeconds+app.LeaseSkew {
		return errors.New("the claim's expiry is too far ahead")
	}
	if err := app.VerifyClaim(s.view.ChainID, c); err != nil {
		return err
	}
	old, seen := s.claims[c.ID]
	if !seen || (old.Entry != c.Entry && c.Wins(old)) {
		if seen && old.Entry == s.Self {
			s.stats["lost"]++
			s.Log("lease %s… is in use at %s…; refusing it here from now on", c.ID[:12], c.Entry[:12])
		}
		s.claims[c.ID] = c
	}
	s.stats["gossip_in"]++
	return nil
}

func (s *Service) Status() map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	st := map[string]any{"self": s.Self, "claims": len(s.claims), "stats": s.stats}
	if s.view != nil {
		gateways, peers := 0, 0
		for _, p := range s.view.Snodes {
			if p.LeaseKey != nil {
				gateways++
			}
			if p.Gossip != "" {
				peers++
			}
		}
		st["chain_id"], st["gateways"], st["gossip_peers"], st["active_snodes"] = s.view.ChainID, gateways, peers, len(s.view.Snodes)
		st["lease_seconds"], st["min_hashrate"] = s.view.Params.LeaseSeconds, s.view.Params.MinHashrate
	}
	return st
}

// ---------------------------------------------------------------- HTTP

func (s *Service) LocalHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /check", func(w http.ResponseWriter, r *http.Request) {
		var req struct {
			Lease app.Lease `json:"lease"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, maxBody)).Decode(&req); err != nil {
			writeJSON(w, http.StatusBadRequest, CheckResult{Reason: "bad request: " + err.Error()})
			return
		}
		writeJSON(w, http.StatusOK, s.Check(req.Lease))
	})
	mux.HandleFunc("GET /status", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, s.Status())
	})
	return mux
}

func (s *Service) GossipHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /gossip", func(w http.ResponseWriter, r *http.Request) {
		var c app.LeaseClaim
		if err := json.NewDecoder(io.LimitReader(r.Body, maxBody)).Decode(&c); err != nil {
			http.Error(w, "bad claim", http.StatusBadRequest)
			return
		}
		if err := s.Receive(c); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	})
	return mux
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	json.NewEncoder(w).Encode(v)
}
