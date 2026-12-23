package main

// Router contacts (app/contacts.go): read this snode's own from llarpd, swap contacts
// with the ledger nodes we're connected to, and keep the file llarpd reads them from.

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"sync"
	"time"

	cmtlog "github.com/cometbft/cometbft/libs/log"

	"github.com/dwarner5522/xmr-llarp-snode/ledgerd/app"
)

const (
	contactsTick  = 10 * time.Second
	contactsEvery = time.Minute // between exchanges, once one has worked
	maxReply      = 4 << 20
)

func keepContacts(ctx context.Context, a *app.App, own, out, rpc string, logger cmtlog.Logger) {
	t := time.NewTicker(contactsTick)
	defer t.Stop()
	var last []byte
	var exchanged time.Time
	known, lastErr := map[string]bool{}, ""
	for {
		if own != "" {
			if raw, err := os.ReadFile(own); err == nil {
				// (nothing is kept until the snode is registered)
				if _, err := a.AddContacts([][]byte{raw}); err != nil && err.Error() != lastErr {
					lastErr = err.Error()
					logger.Error("this snode's contact", "file", own, "err", err)
				}
			}
		}
		if time.Since(exchanged) >= contactsEvery && exchangeContacts(ctx, a, rpc) > 0 {
			exchanged = time.Now()
		}
		list := a.Contacts()
		for _, c := range list {
			if !known[c.Snode] {
				known[c.Snode] = true
				logger.Info("have the router contact of a snode", "snode", c.Snode[:12])
			}
		}
		if text := app.ContactsFile(list); out != "" && len(list) > 0 && !bytes.Equal(text, last) {
			if err := replaceFile(out, text); err != nil {
				logger.Error("contacts", "err", err)
			} else {
				last = text
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

func replaceFile(path string, data []byte) error {
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// exchangeContacts gives our contacts to every connected ledger node whose RPC answers,
// and takes theirs. Returns how many answered. Peers without this are skipped.
func exchangeContacts(ctx context.Context, a *app.App, rpc string) int {
	mine := []string{}
	for _, c := range a.Contacts() {
		mine = append(mine, base64.StdEncoding.EncodeToString(c.Raw))
	}
	data, _ := json.Marshal(mine)
	var wg sync.WaitGroup
	var mu sync.Mutex
	answered := 0
	for _, peer := range peerRPCs(ctx, rpc) {
		wg.Add(1)
		go func() {
			defer wg.Done()
			theirs, err := askContacts(ctx, peer, data)
			if err != nil {
				return
			}
			a.AddContacts(theirs)
			mu.Lock()
			answered++
			mu.Unlock()
		}()
	}
	wg.Wait()
	return answered
}

// peerRPCs: the RPC addresses of the nodes this one is connected to, at the address we
// see them at (what a node says about its own RPC is only good for the port).
func peerRPCs(ctx context.Context, rpc string) []string {
	var info struct {
		Peers []struct {
			RemoteIP string `json:"remote_ip"`
			NodeInfo struct {
				Other struct {
					RPC string `json:"rpc_address"`
				} `json:"other"`
			} `json:"node_info"`
		} `json:"peers"`
	}
	if rpcCall(ctx, rpc, "net_info", map[string]any{}, &info) != nil {
		return nil
	}
	var out []string
	for _, p := range info.Peers {
		u, err := url.Parse(p.NodeInfo.Other.RPC)
		if err != nil || u.Port() == "" {
			continue
		}
		listens, peer := net.ParseIP(u.Hostname()), net.ParseIP(p.RemoteIP)
		if peer == nil || (listens != nil && listens.IsLoopback() && !peer.IsLoopback()) {
			continue // not shared
		}
		out = append(out, "http://"+net.JoinHostPort(p.RemoteIP, u.Port()))
	}
	return out
}

func askContacts(ctx context.Context, peer string, mine []byte) ([][]byte, error) {
	var r struct {
		Response struct {
			Code  uint32 `json:"code"`
			Value []byte `json:"value"`
		} `json:"response"`
	}
	// (CometBFT takes the data as hex)
	if err := rpcCall(ctx, peer, "abci_query", map[string]any{"path": "/contacts/exchange", "data": hex.EncodeToString(mine)}, &r); err != nil {
		return nil, err
	}
	var list []app.Contact
	if r.Response.Code != app.CodeOK {
		return nil, errors.New("this node doesn't share contacts")
	}
	if err := json.Unmarshal(r.Response.Value, &list); err != nil {
		return nil, err
	}
	raws := make([][]byte, len(list))
	for i, c := range list {
		raws[i] = c.Raw
	}
	return raws, nil
}

// rpcCall is call() for nodes we don't run: a short timeout and a limited reply.
func rpcCall(ctx context.Context, rpc, method string, params, out any) error {
	ctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	body, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, rpc, bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	client := http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxReply))
	if err != nil {
		return err
	}
	var r struct {
		Result json.RawMessage `json:"result"`
	}
	if err := json.Unmarshal(raw, &r); err != nil {
		return err
	}
	if len(r.Result) == 0 {
		return errors.New("the RPC call failed")
	}
	return json.Unmarshal(r.Result, out)
}
