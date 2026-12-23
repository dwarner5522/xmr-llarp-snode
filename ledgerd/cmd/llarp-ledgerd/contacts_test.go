package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"slices"
	"testing"
)

func TestPeerRPCs(t *testing.T) {
	peer := func(ip, rpc string) string {
		return `{"remote_ip":"` + ip + `","node_info":{"other":{"rpc_address":"` + rpc + `"}}}`
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte(`{"result":{"peers":[` + peer("1.2.3.4", "tcp://0.0.0.0:26667") + "," +
			peer("1.2.3.5", "tcp://127.0.0.1:26667") + "," + // its RPC is private
			peer("2001:db8::1", "tcp://[::]:26657") + "," +
			peer("nonsense", "tcp://0.0.0.0:1") + "," + peer("1.2.3.6", "") + `]}}`))
	}))
	defer srv.Close()
	want := []string{"http://1.2.3.4:26667", "http://[2001:db8::1]:26657"}
	if got := peerRPCs(context.Background(), srv.URL); !slices.Equal(got, want) {
		t.Fatalf("%v", got)
	}
	if got := peerRPCs(context.Background(), "http://127.0.0.1:1"); got != nil {
		t.Fatalf("%v", got)
	}
}
