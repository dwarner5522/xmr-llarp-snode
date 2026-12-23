// llarp-ledgerd: the LLARP_Monero snode ledger, a CometBFT ABCI application.
//
//	llarp-ledgerd serve [-addr tcp://127.0.0.1:26658] [-monerod URL] [-wallet-rpc URL ...]
//	llarp-ledgerd pubkey -key <llarpd identity key>
//	llarp-ledgerd prepare-registration -key <file> -operator <address> -operator-amount <XMR> [-fee <percent>] [-reserve address=XMR ...]
//	llarp-ledgerd register -prepared <file> (-proof <file> | -wallet-rpc URL)
//	llarp-ledgerd contribute -snode <pubkey> -address <address> -amount <XMR> (-proof <file> | -wallet-rpc URL)
//	llarp-ledgerd withdraw -snode <pubkey> -address <address> -wallet-rpc URL
//	llarp-ledgerd deregister -snode <pubkey> (-key <file> | -address <operator> -wallet-rpc URL)
//	llarp-ledgerd stake-spent -key-image <hex> -txid <hex>
//	llarp-ledgerd pay -amount <XMR> [-snode <pubkey>] [-dry-run] -wallet-rpc URL
//	llarp-ledgerd prove-payment -snode <pubkey> -epoch <n> -txid <hex> -wallet-rpc URL
//	llarp-ledgerd query [-path /snodes]
//
// The chain id comes from the CometBFT node (-rpc). Proofs and wallet signatures come
// from a monero-wallet-rpc with the right wallet open, or from a file. Snode-key
// signatures are made here, in Go, because Python's standard library has no ed25519.
package main

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math/big"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	abciserver "github.com/cometbft/cometbft/abci/server"
	cmtlog "github.com/cometbft/cometbft/libs/log"

	"github.com/dwarner5522/xmr-llarp-snode/ledgerd/app"
	"github.com/dwarner5522/xmr-llarp-snode/ledgerd/monero"
)

const defaultRPC = "http://127.0.0.1:26657"

var commands = map[string]func([]string) error{
	"serve": serve, "pubkey": pubkey, "prepare-registration": prepareRegistration, "register": register,
	"contribute": contribute, "withdraw": withdraw, "deregister": deregister, "stake-spent": stakeSpent, "query": query,
	"pay": pay, "prove-payment": provePayment,
	"validator-key": validatorKey,
	"lease-config":  leaseConfig, "pass-claim": passClaim, "leases-serve": leasesServe,
}

func main() {
	if len(os.Args) < 2 || commands[os.Args[1]] == nil {
		usage()
	}
	if err := commands[os.Args[1]](os.Args[2:]); err != nil {
		fmt.Fprintln(os.Stderr, "llarp-ledgerd:", err)
		os.Exit(1)
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: llarp-ledgerd serve|pubkey|validator-key|prepare-registration|register|contribute|withdraw|deregister|stake-spent|pay|prove-payment|query|lease-config|pass-claim|leases-serve [flags]")
	os.Exit(2)
}

func serve(args []string) error {
	fs := flag.NewFlagSet("serve", flag.ExitOnError)
	addr := fs.String("addr", "tcp://127.0.0.1:26658", "ABCI listen address (unix:// or tcp://)")
	daemonURL := fs.String("monerod", "", "this validator's monerod RPC, e.g. http://127.0.0.1:38081")
	daemonLogin := fs.String("monerod-login", "", "monerod RPC user:password; default $LEDGERD_MONEROD_LOGIN")
	walletURL := fs.String("wallet-rpc", "", "a monero-wallet-rpc with any wallet open, for proof checks")
	walletLogin := fs.String("wallet-login", "", "monero-wallet-rpc user:password; default $LEDGERD_WALLET_LOGIN")
	keyPath := fs.String("key", "", "this snode's llarpd identity key: join the validator committee automatically")
	rpc := fs.String("rpc", defaultRPC, "this node's CometBFT RPC (for joining the committee)")
	watchEvery := fs.Duration("watch", 15*time.Second, "how often to scan Monero for spent stakes")
	whitelistOut := fs.String("whitelist-out", "", "keep this file listing the ledger's snodes for llarpd ([router] ledger-whitelist)")
	contactPath := fs.String("contact", "", "this snode's signed router contact (llarpd's self.signed), to share with the other ledger nodes")
	contactsOut := fs.String("contacts-out", "", "keep this file of the snodes' router contacts for llarpd ([router] ledger-contacts)")
	statePath := fs.String("state", "", "save the ledger's state in this file, so a restart replays only the newest blocks")
	saveEvery := fs.Duration("save-every", time.Minute, "how often to save it (also on shutdown)")
	fs.Parse(args)
	if *walletLogin == "" {
		*walletLogin = os.Getenv("LEDGERD_WALLET_LOGIN")
	}
	if *daemonLogin == "" {
		*daemonLogin = os.Getenv("LEDGERD_MONEROD_LOGIN")
	}

	logger := cmtlog.NewTMLogger(cmtlog.NewSyncWriter(os.Stdout))
	var m app.Monero
	if *daemonURL != "" && *walletURL != "" {
		m = app.Node{
			Daemon: monero.Daemon{C: monero.New(*daemonURL, *daemonLogin, 60*time.Second)},
			Wallet: monero.Wallet{C: monero.New(*walletURL, *walletLogin, 120*time.Second)},
		}
	} else {
		logger.Error("no -monerod and -wallet-rpc: this node can't check stakes and will reject every proposal that has one")
	}
	a := app.New(logger, m)
	if *statePath != "" {
		a.PersistTo(*statePath, *saveEvery)
	}
	srv, err := abciserver.NewServer(*addr, "socket", a)
	if err != nil {
		return err
	}
	srv.SetLogger(logger.With("module", "abci-server"))
	if err := srv.Start(); err != nil {
		return err
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	a.StartWatcher(ctx, *watchEvery)
	if *whitelistOut != "" {
		go writeWhitelist(ctx, a, *whitelistOut, logger)
	}
	if *contactPath != "" || *contactsOut != "" {
		go keepContacts(ctx, a, *contactPath, *contactsOut, *rpc, logger)
	}
	if *keyPath != "" {
		priv, err := loadKey(*keyPath)
		if err != nil {
			return err
		}
		go autoJoin(ctx, a, priv, *rpc, logger)
	}
	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGINT, syscall.SIGTERM)
	<-sig
	err = srv.Stop()
	if serr := a.Save(); serr != nil {
		logger.Error("couldn't save the state", "err", serr)
	}
	return err
}

// autoJoin offers this snode to the validator committee whenever it's active but not
// validating (first registration, or after being dropped for missing blocks), once this
// ledger node has caught up, so it never joins while it can't sign.
func autoJoin(ctx context.Context, a *app.App, priv ed25519.PrivateKey, rpc string, logger cmtlog.Logger) {
	pk := hex.EncodeToString(priv.Public().(ed25519.PublicKey))
	t := time.NewTicker(20 * time.Second)
	defer t.Stop()
	var lastTry time.Time
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
		st := a.Committed()
		sn, ok := st.Snodes[pk]
		if !ok || sn.Status != app.StatusActive || sn.Validator || time.Since(lastTry) < time.Minute {
			continue
		}
		res, err := call(rpc, "status", map[string]any{})
		if err != nil {
			continue
		}
		var s struct {
			SyncInfo struct {
				CatchingUp bool `json:"catching_up"`
			} `json:"sync_info"`
		}
		if json.Unmarshal(res, &s) != nil || s.SyncInfo.CatchingUp {
			continue
		}
		lastTry = time.Now()
		tx, err := app.KeySignedTx(a.ChainID(), app.TxValidatorJoin, app.ValidatorJoinBody{SnodePubkey: pk, Epoch: st.Epoch}, priv)
		if err != nil {
			continue
		}
		res, err = call(rpc, "broadcast_tx_sync", map[string]any{"tx": base64.StdEncoding.EncodeToString(tx)})
		var r struct {
			Code uint32 `json:"code"`
			Log  string `json:"log"`
		}
		switch {
		case err != nil:
			logger.Error("validator_join", "err", err)
		case json.Unmarshal(res, &r) == nil && r.Code != app.CodeOK:
			logger.Error("validator_join rejected", "code", r.Code, "log", r.Log)
		default:
			logger.Info("asked to join the validator committee", "snode", pk[:12], "epoch", st.Epoch)
		}
	}
}

// writeWhitelist keeps llarpd's view of the network in step with the ledger (M6): active
// snodes may carry paths, pending ones may connect. The file only changes when the list
// does, and is replaced atomically so llarpd never reads half of it.
func writeWhitelist(ctx context.Context, a *app.App, path string, logger cmtlog.Logger) {
	t := time.NewTicker(5 * time.Second)
	defer t.Stop()
	last := ""
	for {
		text := app.WhitelistText(a.Committed())
		if text != last {
			tmp := path + ".tmp"
			if err := os.WriteFile(tmp, []byte(text), 0o644); err != nil {
				logger.Error("whitelist", "err", err)
			} else if err := os.Rename(tmp, path); err != nil {
				logger.Error("whitelist", "err", err)
			} else {
				last = text
				logger.Info("wrote the snode whitelist for llarpd", "file", path)
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

// validatorKey writes CometBFT's priv_validator_key.json from the snode's identity key,
// so the snode validates with the key the ledger already knows it by.
func validatorKey(args []string) error {
	fs := flag.NewFlagSet("validator-key", flag.ExitOnError)
	keyPath := fs.String("key", "", "llarpd identity key file")
	out := fs.String("out", "", "where to write priv_validator_key.json")
	fs.Parse(args)
	priv, err := loadKey(*keyPath)
	if err != nil {
		return err
	}
	pub := priv.Public().(ed25519.PublicKey)
	doc := map[string]any{
		"address":  app.ValidatorAddress(hex.EncodeToString(pub)),
		"pub_key":  map[string]string{"type": "tendermint/PubKeyEd25519", "value": base64.StdEncoding.EncodeToString(pub)},
		"priv_key": map[string]string{"type": "tendermint/PrivKeyEd25519", "value": base64.StdEncoding.EncodeToString(priv)},
	}
	b, _ := json.MarshalIndent(doc, "", "  ")
	return os.WriteFile(*out, append(b, '\n'), 0o600)
}

// loadKey reads an llarpd secret key file: raw 64 bytes or a bencoded 64-byte string.
// libsodium stores seed||pubkey, which is exactly Go's ed25519.PrivateKey layout.
func loadKey(path string) (ed25519.PrivateKey, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if len(data) != ed25519.PrivateKeySize {
		const prefix = "64:"
		if !bytes.HasPrefix(data, []byte(prefix)) || len(data) < len(prefix)+ed25519.PrivateKeySize {
			return nil, errors.New("unrecognised key file format (want raw or bencoded 64-byte secret)")
		}
		data = data[len(prefix) : len(prefix)+ed25519.PrivateKeySize]
	}
	priv := ed25519.NewKeyFromSeed(data[:ed25519.SeedSize])
	if !bytes.Equal(priv, data) {
		return nil, errors.New("key file's public half doesn't match its seed")
	}
	return priv, nil
}

func pubkey(args []string) error {
	fs := flag.NewFlagSet("pubkey", flag.ExitOnError)
	keyPath := fs.String("key", "", "llarpd identity key file")
	fs.Parse(args)
	priv, err := loadKey(*keyPath)
	if err != nil {
		return err
	}
	pub := priv.Public().(ed25519.PublicKey)
	fmt.Printf("%s %s.snode\n", hex.EncodeToString(pub), b32z(pub))
	return nil
}

// ---------------------------------------------------------------- wallet side

// walletFlags: a monero-wallet-rpc with the staker's wallet open.
type walletFlags struct{ url, login *string }

func addWallet(fs *flag.FlagSet) walletFlags {
	return walletFlags{
		url:   fs.String("wallet-rpc", "", "monero-wallet-rpc with the wallet open, e.g. http://127.0.0.1:38093"),
		login: fs.String("wallet-login", "", "monero-wallet-rpc user:password; default $LEDGERD_WALLET_LOGIN"),
	}
}

func (w walletFlags) client() (monero.Wallet, error) {
	if *w.url == "" {
		return monero.Wallet{}, errors.New("need -wallet-rpc")
	}
	login := *w.login
	if login == "" {
		login = os.Getenv("LEDGERD_WALLET_LOGIN")
	}
	return monero.Wallet{C: monero.New(*w.url, login, 300*time.Second)}, nil
}

// openWallet checks that the wallet open in monero-wallet-rpc is address's.
func (w walletFlags) openWallet(address string) (monero.Wallet, error) {
	wal, err := w.client()
	if err != nil {
		return wal, err
	}
	var r struct {
		Address string `json:"address"`
	}
	if err := wal.C.Call("get_address", map[string]any{"account_index": 0}, &r); err != nil {
		return wal, err
	}
	if r.Address != address {
		return wal, fmt.Errorf("the open wallet is %s…, not %s…", r.Address[:12], address[:12])
	}
	return wal, nil
}

func reserveProof(w walletFlags, proofFile *string, account *uint, address, message string, amount uint64) (string, error) {
	if *proofFile != "" {
		b, err := os.ReadFile(*proofFile)
		return strings.TrimSpace(string(b)), err
	}
	wal, err := w.openWallet(address)
	if err != nil {
		return "", err
	}
	var r struct {
		Signature string `json:"signature"`
	}
	err = wal.C.Call("get_reserve_proof", map[string]any{
		"all": false, "account_index": *account, "amount": amount, "message": message,
	}, &r)
	return r.Signature, err
}

func walletSign(w walletFlags, address, message string) (string, error) {
	wal, err := w.openWallet(address)
	if err != nil {
		return "", err
	}
	var r struct {
		Signature string `json:"signature"`
	}
	err = wal.C.Call("sign", map[string]any{"data": message}, &r)
	return r.Signature, err
}

// parseXMR turns "12.5" into piconero exactly; more than 12 decimals is an error.
func parseXMR(s string) (uint64, error) {
	r, ok := new(big.Rat).SetString(strings.TrimSpace(s))
	if !ok || r.Sign() <= 0 {
		return 0, fmt.Errorf("not a positive XMR amount: %q", s)
	}
	r.Mul(r, new(big.Rat).SetInt64(app.Atomic))
	if !r.IsInt() || !r.Num().IsUint64() {
		return 0, fmt.Errorf("bad XMR amount (at most 12 decimals): %q", s)
	}
	return r.Num().Uint64(), nil
}

// ---------------------------------------------------------------- commands

func prepareRegistration(args []string) error {
	fs := flag.NewFlagSet("prepare-registration", flag.ExitOnError)
	keyPath := fs.String("key", "", "llarpd identity key file")
	operator := fs.String("operator", "", "operator's primary Monero address")
	opAmount := fs.String("operator-amount", "", "operator stake in XMR")
	fee := fs.String("fee", "0", "operator fee, percent of each payout (e.g. 5 or 2.5)")
	expiry := fs.Duration("expiry", 13*24*time.Hour, "how long the prepared registration stays valid")
	var reserves multiFlag
	fs.Var(&reserves, "reserve", "reserved spot address=XMR (repeatable)")
	format := fs.String("format", "line", "output: line (one pasteable line) or json")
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
	amount, err := parseXMR(*opAmount)
	if err != nil {
		return fmt.Errorf("-operator-amount: %w", err)
	}
	feeRat, ok := new(big.Rat).SetString(*fee)
	if !ok || feeRat.Sign() < 0 {
		return fmt.Errorf("-fee: bad percent %q", *fee)
	}
	feeRat.Mul(feeRat, big.NewRat(100, 1))
	if !feeRat.IsInt() || feeRat.Num().Int64() > 10000 {
		return errors.New("-fee: at most 100, in steps of 0.01")
	}
	reg := app.Registration{
		SnodePubkey:    hex.EncodeToString(priv.Public().(ed25519.PublicKey)),
		Operator:       *operator,
		OperatorAmount: amount,
		FeeBps:         uint64(feeRat.Num().Int64()),
		Reserved:       []app.Reserved{},
		Expiry:         time.Now().Add(*expiry).Unix(),
	}
	for _, r := range reserves {
		addr, amt, ok := strings.Cut(r, "=")
		if !ok {
			return fmt.Errorf("-reserve %q: want address=XMR", r)
		}
		v, err := parseXMR(amt)
		if err != nil {
			return err
		}
		reg.Reserved = append(reg.Reserved, app.Reserved{Address: addr, Amount: v})
	}
	prepared, err := app.PrepareRegistration(chainID, reg, priv)
	if err != nil {
		return err
	}
	if *format == "json" {
		out, _ := json.Marshal(prepared)
		fmt.Println(string(out))
		return nil
	}
	line, err := prepared.Line()
	if err != nil {
		return err
	}
	fmt.Println(line)
	return nil
}

func register(args []string) error {
	fs := flag.NewFlagSet("register", flag.ExitOnError)
	preparedArg := fs.String("prepared", "", "prepare-registration's output: the llarp-register:... line, a file holding it, or - for stdin")
	proofFile := fs.String("proof", "", "reserve proof file (else made by -wallet-rpc)")
	account := fs.Uint("account", 0, "wallet account to stake from")
	w := addWallet(fs)
	rpc := fs.String("rpc", defaultRPC, "CometBFT RPC")
	fs.Parse(args)
	var raw []byte
	var err error
	switch {
	case *preparedArg == "-":
		raw, err = io.ReadAll(os.Stdin)
	case strings.HasPrefix(*preparedArg, app.PreparedLinePrefix):
		raw = []byte(*preparedArg)
	default:
		raw, err = os.ReadFile(*preparedArg)
	}
	if err != nil {
		return err
	}
	pp, err := app.ParsePrepared(string(raw))
	if err != nil {
		return err
	}
	p := *pp
	var reg app.Registration
	if err := json.Unmarshal(p.Registration, &reg); err != nil {
		return err
	}
	chainID, err := chainID(*rpc)
	if err != nil {
		return err
	}
	proof, err := reserveProof(w, proofFile, account, reg.Operator,
		app.StakeMessage(chainID, reg.SnodePubkey, reg.Operator), reg.OperatorAmount)
	if err != nil {
		return err
	}
	tx, err := app.RegisterTx(&p, proof)
	if err != nil {
		return err
	}
	return broadcast(*rpc, tx)
}

func contribute(args []string) error {
	fs := flag.NewFlagSet("contribute", flag.ExitOnError)
	snode := fs.String("snode", "", "snode pubkey (hex)")
	address := fs.String("address", "", "contributor's primary Monero address")
	amountS := fs.String("amount", "", "stake in XMR")
	proofFile := fs.String("proof", "", "reserve proof file (else made by -wallet-rpc)")
	account := fs.Uint("account", 0, "wallet account to stake from")
	w := addWallet(fs)
	rpc := fs.String("rpc", defaultRPC, "CometBFT RPC")
	fs.Parse(args)
	amount, err := parseXMR(*amountS)
	if err != nil {
		return err
	}
	chainID, err := chainID(*rpc)
	if err != nil {
		return err
	}
	proof, err := reserveProof(w, proofFile, account, *address, app.StakeMessage(chainID, *snode, *address), amount)
	if err != nil {
		return err
	}
	tx, err := app.UnsignedTx(app.TxContribute, app.ContributeBody{SnodePubkey: *snode, Address: *address, Amount: amount, Proof: proof})
	if err != nil {
		return err
	}
	return broadcast(*rpc, tx)
}

func withdraw(args []string) error {
	fs := flag.NewFlagSet("withdraw", flag.ExitOnError)
	snode := fs.String("snode", "", "snode pubkey (hex)")
	address := fs.String("address", "", "contributor's primary Monero address")
	w := addWallet(fs)
	rpc := fs.String("rpc", defaultRPC, "CometBFT RPC")
	fs.Parse(args)
	chainID, err := chainID(*rpc)
	if err != nil {
		return err
	}
	nonce := uint64(time.Now().UnixNano())
	sig, err := walletSign(w, *address, app.WithdrawMessage(chainID, *snode, *address, nonce))
	if err != nil {
		return err
	}
	tx, err := app.UnsignedTx(app.TxWithdraw, app.WithdrawBody{SnodePubkey: *snode, Address: *address, Nonce: nonce, Signature: sig})
	if err != nil {
		return err
	}
	return broadcast(*rpc, tx)
}

func deregister(args []string) error {
	fs := flag.NewFlagSet("deregister", flag.ExitOnError)
	snode := fs.String("snode", "", "snode pubkey (hex); default: the -key's")
	keyPath := fs.String("key", "", "llarpd identity key file (sign with the snode key)")
	address := fs.String("address", "", "operator address (sign with the operator's wallet instead)")
	w := addWallet(fs)
	rpc := fs.String("rpc", defaultRPC, "CometBFT RPC")
	fs.Parse(args)
	chainID, err := chainID(*rpc)
	if err != nil {
		return err
	}
	var tx []byte
	if *keyPath != "" {
		priv, err := loadKey(*keyPath)
		if err != nil {
			return err
		}
		pk := hex.EncodeToString(priv.Public().(ed25519.PublicKey))
		if *snode != "" && *snode != pk {
			return errors.New("-snode doesn't match -key")
		}
		tx, err = app.KeySignedTx(chainID, app.TxDeregister, app.DeregisterBody{SnodePubkey: pk, Nonce: uint64(time.Now().UnixNano())}, priv)
		if err != nil {
			return err
		}
	} else {
		nonce := uint64(time.Now().UnixNano())
		sig, err := walletSign(w, *address, app.DeregisterMessage(chainID, *snode, nonce))
		if err != nil {
			return err
		}
		tx, err = app.UnsignedTx(app.TxDeregister, app.DeregisterBody{SnodePubkey: *snode, Address: *address, Nonce: nonce, Signature: sig})
		if err != nil {
			return err
		}
	}
	return broadcast(*rpc, tx)
}

func stakeSpent(args []string) error {
	fs := flag.NewFlagSet("stake-spent", flag.ExitOnError)
	ki := fs.String("key-image", "", "the staked output's key image (hex)")
	txid := fs.String("txid", "", "the transaction that spent it (hex)")
	rpc := fs.String("rpc", defaultRPC, "CometBFT RPC")
	fs.Parse(args)
	tx, err := app.UnsignedTx(app.TxStakeSpent, app.StakeSpentBody{KeyImage: *ki, TxID: *txid})
	if err != nil {
		return err
	}
	return broadcast(*rpc, tx)
}

func chainID(rpc string) (string, error) {
	res, err := call(rpc, "status", map[string]any{})
	if err != nil {
		return "", fmt.Errorf("can't ask the ledger node for its chain id: %w", err)
	}
	var r struct {
		NodeInfo struct {
			Network string `json:"network"`
		} `json:"node_info"`
	}
	if err := json.Unmarshal(res, &r); err != nil || r.NodeInfo.Network == "" {
		return "", errors.New("the ledger node didn't report a chain id")
	}
	return r.NodeInfo.Network, nil
}

type multiFlag []string

func (m *multiFlag) String() string     { return strings.Join(*m, ",") }
func (m *multiFlag) Set(v string) error { *m = append(*m, v); return nil }

func query(args []string) error {
	fs := flag.NewFlagSet("query", flag.ExitOnError)
	path := fs.String("path", "/snodes", "query path: /snodes, /snode/<pubkey>, /payees, /schedule, /payments, /rewards/<address>, /validators, /params, /state, /keyimage/<hex>, /leases")
	rpc := fs.String("rpc", defaultRPC, "CometBFT RPC")
	fs.Parse(args)
	value, err := abciQuery(*rpc, *path)
	if err != nil {
		return err
	}
	var pretty bytes.Buffer
	if err := json.Indent(&pretty, value, "", "  "); err != nil {
		return err
	}
	fmt.Println(pretty.String())
	return nil
}

// abciQuery asks the ledger app (through CometBFT) and returns the JSON answer.
func abciQuery(rpc, path string) ([]byte, error) {
	res, err := call(rpc, "abci_query", map[string]any{"path": path})
	if err != nil {
		return nil, err
	}
	var r struct {
		Response struct {
			Code  uint32 `json:"code"`
			Log   string `json:"log"`
			Value []byte `json:"value"` // base64 in JSON
		} `json:"response"`
	}
	if err := json.Unmarshal(res, &r); err != nil {
		return nil, err
	}
	if r.Response.Code != app.CodeOK {
		return nil, errors.New(r.Response.Log)
	}
	return r.Response.Value, nil
}

// ---------------------------------------------------------------- payouts (M7)

// pay sends each of this epoch's payees (or one) amount XMR, in one Monero transaction
// per snode, divided by the split the ledger froze for the epoch. It prints one JSON
// line per transaction; prove-payment takes it from there once it's 10 blocks deep.
func pay(args []string) error {
	fs := flag.NewFlagSet("pay", flag.ExitOnError)
	amountS := fs.String("amount", "", "XMR to pay each payee snode")
	snode := fs.String("snode", "", "pay only this payee (pubkey hex)")
	account := fs.Uint("account", 0, "wallet account to pay from")
	dry := fs.Bool("dry-run", false, "build the transactions and show the fees, but don't send")
	w := addWallet(fs)
	rpc := fs.String("rpc", defaultRPC, "CometBFT RPC")
	fs.Parse(args)
	amount, err := parseXMR(*amountS)
	if err != nil {
		return err
	}
	raw, err := abciQuery(*rpc, "/payees")
	if err != nil {
		return err
	}
	var payees struct {
		Epoch  int64                `json:"epoch"`
		Payees []app.ScheduledPayee `json:"payees"`
	}
	if err := json.Unmarshal(raw, &payees); err != nil {
		return err
	}
	var todo []app.ScheduledPayee
	for _, p := range payees.Payees {
		if *snode == "" || p.Snode == *snode {
			todo = append(todo, p)
		}
	}
	if len(todo) == 0 {
		if *snode != "" {
			return fmt.Errorf("%s… isn't a payee in epoch %d", (*snode)[:12], payees.Epoch)
		}
		return fmt.Errorf("epoch %d has no payees yet", payees.Epoch)
	}
	wal, err := w.client()
	if err != nil {
		return err
	}
	for _, p := range todo {
		var dests []map[string]any
		for _, o := range app.PayAmounts(p.Split, amount) {
			if o.Amount == 0 {
				continue // a share too small for this payment; the credit ignores 0-ppm shares
			}
			dests = append(dests, map[string]any{"address": o.Address, "amount": o.Amount})
		}
		var r struct {
			TxHash string `json:"tx_hash"`
			Fee    uint64 `json:"fee"`
		}
		if err := wal.C.Call("transfer", map[string]any{"destinations": dests, "account_index": *account,
			"priority": 0, "do_not_relay": *dry}, &r); err != nil {
			return fmt.Errorf("paying %s…: %w", p.Snode[:12], err)
		}
		line, _ := json.Marshal(map[string]any{"snode": p.Snode, "epoch": payees.Epoch, "txid": r.TxHash,
			"amount": amount, "fee": r.Fee, "outputs": len(dests), "sent": !*dry})
		fmt.Println(string(line))
	}
	return nil
}

// provePayment posts a payment_proof: a tx proof for every contributor in the epoch's
// split, made by the paying wallet (only the sender can prove every output).
func provePayment(args []string) error {
	fs := flag.NewFlagSet("prove-payment", flag.ExitOnError)
	snode := fs.String("snode", "", "the payee snode (pubkey hex)")
	epoch := fs.Int64("epoch", 0, "the epoch it was paid for")
	txid := fs.String("txid", "", "the Monero transaction")
	w := addWallet(fs)
	rpc := fs.String("rpc", defaultRPC, "CometBFT RPC")
	fs.Parse(args)
	raw, err := abciQuery(*rpc, "/schedule")
	if err != nil {
		return err
	}
	var sched struct {
		Schedule []app.PayeeEpoch `json:"schedule"`
	}
	if err := json.Unmarshal(raw, &sched); err != nil {
		return err
	}
	var split []app.Share
	for _, e := range sched.Schedule {
		if e.Epoch == *epoch {
			for _, p := range e.Payees {
				if p.Snode == *snode {
					split = p.Split
				}
			}
		}
	}
	if split == nil {
		return fmt.Errorf("the ledger has no epoch %d payee %s (too old, or not a payee)", *epoch, *snode)
	}
	raw, err = abciQuery(*rpc, "/params")
	if err != nil {
		return err
	}
	var params struct {
		ChainID string     `json:"chain_id"`
		Params  app.Params `json:"params"`
	}
	if err := json.Unmarshal(raw, &params); err != nil {
		return err
	}
	wal, err := w.client()
	if err != nil {
		return err
	}
	var t struct {
		Transfer struct {
			Height        uint64 `json:"height"`
			Confirmations uint64 `json:"confirmations"`
		} `json:"transfer"`
	}
	if err := wal.C.Call("get_transfer_by_txid", map[string]any{"txid": *txid}, &t); err != nil {
		return fmt.Errorf("this wallet doesn't know %s…: %w", (*txid)[:12], err)
	}
	if t.Transfer.Height == 0 {
		return errors.New("the transaction is still in the mempool")
	}
	if t.Transfer.Confirmations < params.Params.Confirmations {
		return fmt.Errorf("the transaction has %d of %d confirmations; try again in a few blocks",
			t.Transfer.Confirmations, params.Params.Confirmations)
	}
	msg := app.PaymentMessage(params.ChainID, *snode, *epoch)
	body := app.PaymentProofBody{SnodePubkey: *snode, Epoch: *epoch, TxID: *txid, TxHeight: t.Transfer.Height}
	for _, sh := range split {
		if sh.PPM == 0 {
			continue
		}
		var p struct {
			Signature string `json:"signature"`
		}
		if err := wal.C.Call("get_tx_proof", map[string]any{"txid": *txid, "address": sh.Address, "message": msg}, &p); err != nil {
			if strings.Contains(err.Error(), "No funds received") {
				return fmt.Errorf("that transaction doesn't pay contributor %s… (a payment must pay every contributor in the split)", sh.Address[:12])
			}
			return fmt.Errorf("tx proof for %s…: %w", sh.Address[:12], err)
		}
		c, err := wal.CheckTxProof(*txid, sh.Address, msg, p.Signature)
		if err != nil {
			return err
		}
		if !c.Good || c.Received == 0 {
			return fmt.Errorf("%s… received nothing in that transaction", sh.Address[:12])
		}
		body.Outputs = append(body.Outputs, app.PaymentOutput{Address: sh.Address, Amount: c.Received, Proof: p.Signature})
	}
	tx, err := app.UnsignedTx(app.TxPaymentProof, body)
	if err != nil {
		return err
	}
	return broadcast(*rpc, tx)
}

func broadcast(rpc string, tx []byte) error {
	res, err := call(rpc, "broadcast_tx_sync", map[string]any{"tx": base64.StdEncoding.EncodeToString(tx)})
	if err != nil {
		return err
	}
	var r struct {
		Code uint32 `json:"code"`
		Log  string `json:"log"`
		Hash string `json:"hash"`
	}
	if err := json.Unmarshal(res, &r); err != nil {
		return err
	}
	if r.Code != app.CodeOK {
		return fmt.Errorf("rejected (code %d): %s", r.Code, r.Log)
	}
	// accepted into the mempool; now wait for the block that includes it (or for it to
	// be dropped: a proposer leaves out transactions that no longer fit the state)
	deadline := time.Now().Add(30 * time.Second)
	gone := 0 // seen neither in a block nor in the mempool, twice in a row: dropped
	for time.Now().Before(deadline) {
		time.Sleep(500 * time.Millisecond)
		hb, _ := hex.DecodeString(r.Hash)
		res, err := call(rpc, "tx", map[string]any{"hash": base64.StdEncoding.EncodeToString(hb)})
		if err != nil {
			if strings.Contains(err.Error(), "not found") {
				if out, _ := notInMempool(rpc, r.Hash); out {
					if gone++; gone >= 2 {
						return fmt.Errorf("%s was dropped before it got into a block (the ledger changed under it; check with query)", r.Hash)
					}
				} else {
					gone = 0
				}
				continue
			}
			return err
		}
		var t struct {
			Height   string `json:"height"`
			TxResult struct {
				Code uint32 `json:"code"`
				Log  string `json:"log"`
			} `json:"tx_result"`
		}
		if err := json.Unmarshal(res, &t); err != nil {
			return err
		}
		if t.TxResult.Code != app.CodeOK {
			return fmt.Errorf("%s failed in block %s (code %d): %s", r.Hash, t.Height, t.TxResult.Code, t.TxResult.Log)
		}
		fmt.Printf("%s in block %s: %s\n", r.Hash, t.Height, strings.TrimSpace("ok "+t.TxResult.Log))
		return nil
	}
	fmt.Printf("%s accepted, not in a block yet\n", r.Hash)
	return nil
}

// notInMempool reports whether hash has left the mempool (included or dropped).
func notInMempool(rpc, hash string) (bool, error) {
	res, err := call(rpc, "unconfirmed_txs", map[string]any{"limit": "100"})
	if err != nil {
		return false, err
	}
	var u struct {
		Txs []string `json:"txs"` // base64
	}
	if err := json.Unmarshal(res, &u); err != nil {
		return false, err
	}
	for _, t := range u.Txs {
		raw, _ := base64.StdEncoding.DecodeString(t)
		sum := sha256.Sum256(raw)
		if strings.EqualFold(hex.EncodeToString(sum[:]), hash) {
			return false, nil
		}
	}
	return true, nil
}

// call makes a CometBFT JSON-RPC request and returns its result.
func call(rpc, method string, params map[string]any) (json.RawMessage, error) {
	body, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
	client := http.Client{Timeout: 15 * time.Second}
	resp, err := client.Post(rpc, "application/json", bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, err
	}
	var r struct {
		Result json.RawMessage `json:"result"`
		Error  *struct {
			Message string `json:"message"`
			Data    string `json:"data"`
		} `json:"error"`
	}
	if err := json.Unmarshal(raw, &r); err != nil {
		return nil, fmt.Errorf("bad RPC response: %w", err)
	}
	if r.Error != nil {
		return nil, fmt.Errorf("%s: %s", r.Error.Message, r.Error.Data)
	}
	return r.Result, nil
}

// b32z is llarp's z-base-32, used for .snode and .loki addresses.
func b32z(b []byte) string {
	const alphabet = "ybndrfg8ejkmcpqxot1uwisza345h769"
	var out []byte
	bits, val := 0, 0
	for _, c := range b {
		val = val<<8 | int(c)
		bits += 8
		for bits >= 5 {
			bits -= 5
			out = append(out, alphabet[(val>>bits)&31])
		}
	}
	if bits > 0 {
		out = append(out, alphabet[(val<<(5-bits))&31])
	}
	return string(out)
}
