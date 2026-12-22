package main

// Access leases (G2): lease-config publishes a snode's lease key and gossip address;
// leases-serve runs the snode's lease service.

import (
	"context"
	"crypto/ed25519"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/dwarner5522/xmr-llarp-snode/ledgerd/app"
	"github.com/dwarner5522/xmr-llarp-snode/ledgerd/leases"
)

// leaseConfig sets this snode's lease key and gossip address. A flag left out keeps
// the value the ledger has now; -lease-key none or -gossip none clears it.
func leaseConfig(args []string) error {
	fs := flag.NewFlagSet("lease-config", flag.ExitOnError)
	keyPath := fs.String("key", "", "llarpd identity key file (the snode signs)")
	leaseKey := fs.String("lease-key", "", "the gateway's lease-signing modulus (hex), or none")
	gossip := fs.String("gossip", "", "public host:port of this snode's lease gossip endpoint, or none")
	rpc := fs.String("rpc", defaultRPC, "CometBFT RPC")
	fs.Parse(args)
	priv, err := loadKey(*keyPath)
	if err != nil {
		return err
	}
	pk := hex.EncodeToString(priv.Public().(ed25519.PublicKey))
	chainID, err := chainID(*rpc)
	if err != nil {
		return err
	}
	raw, err := abciQuery(*rpc, "/snode/"+pk)
	if err != nil {
		return fmt.Errorf("this snode isn't on the ledger: %w", err)
	}
	var cur app.Snode
	if err := json.Unmarshal(raw, &cur); err != nil {
		return err
	}
	body := app.LeaseConfigBody{SnodePubkey: pk, LeaseKey: cur.LeaseKey, Gossip: cur.Gossip, Nonce: uint64(time.Now().UnixNano())}
	switch *leaseKey {
	case "":
	case "none":
		body.LeaseKey = ""
	default:
		body.LeaseKey = *leaseKey
	}
	switch *gossip {
	case "":
	case "none":
		body.Gossip = ""
	default:
		body.Gossip = *gossip
	}
	if body.LeaseKey == cur.LeaseKey && body.Gossip == cur.Gossip {
		fmt.Println("unchanged")
		return nil
	}
	tx, err := app.KeySignedTx(chainID, app.TxLeaseConfig, body, priv)
	if err != nil {
		return err
	}
	return broadcast(*rpc, tx)
}

// passClaim records that a Monero transaction paid for one session pass at this gateway.
func passClaim(args []string) error {
	fs := flag.NewFlagSet("pass-claim", flag.ExitOnError)
	keyPath := fs.String("key", "", "llarpd identity key file (the gateway snode signs)")
	txid := fs.String("txid", "", "the Monero transaction that paid")
	session := fs.String("session", "", "the session (sha256 of the client's secret, hex)")
	rpc := fs.String("rpc", defaultRPC, "CometBFT RPC")
	fs.Parse(args)
	priv, err := loadKey(*keyPath)
	if err != nil {
		return err
	}
	chainID, err := chainID(*rpc)
	if err != nil {
		return err
	}
	pk := hex.EncodeToString(priv.Public().(ed25519.PublicKey))
	tx, err := app.KeySignedTx(chainID, app.TxPassClaim, app.PassClaimBody{SnodePubkey: pk, TxID: *txid, Session: *session}, priv)
	if err != nil {
		return err
	}
	return broadcast(*rpc, tx)
}

func leasesServe(args []string) error {
	fs := flag.NewFlagSet("leases-serve", flag.ExitOnError)
	keyPath := fs.String("key", "", "llarpd identity key file (signs this snode's lease claims)")
	listen := fs.String("listen", "127.0.0.1:3345", "local API: /check, /status")
	gossipListen := fs.String("gossip-listen", "0.0.0.0:3346", "gossip endpoint other snodes post claims to")
	rpc := fs.String("rpc", defaultRPC, "CometBFT RPC")
	fs.Parse(args)
	priv, err := loadKey(*keyPath)
	if err != nil {
		return err
	}
	if *listen == "" || *gossipListen == "" {
		return errors.New("-listen and -gossip-listen are required")
	}
	svc := leases.New(priv, func(path string) ([]byte, error) { return abciQuery(*rpc, path) })
	svc.Log = func(f string, v ...any) {
		fmt.Fprintf(os.Stderr, "%s %s\n", time.Now().Format("2006-01-02 15:04:05"), fmt.Sprintf(f, v...))
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	go svc.Run(ctx, 10*time.Second)
	servers := []*http.Server{
		{Addr: *listen, Handler: svc.LocalHandler(), ReadHeaderTimeout: 5 * time.Second},
		{Addr: *gossipListen, Handler: svc.GossipHandler(), ReadHeaderTimeout: 5 * time.Second},
	}
	errs := make(chan error, 2)
	for _, s := range servers {
		go func(s *http.Server) { errs <- s.ListenAndServe() }(s)
	}
	svc.Log("lease service for %s…: local %s, gossip %s", svc.Self[:12], *listen, *gossipListen)
	select {
	case <-ctx.Done():
	case err := <-errs:
		return err
	}
	for _, s := range servers {
		s.Close()
	}
	return nil
}
