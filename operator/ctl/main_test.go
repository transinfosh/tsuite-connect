package main

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"golang.org/x/crypto/ssh"
)

const testID = "012345abcdef"

func TestClaimUsesCompatibleWireFormat(t *testing.T) {
	_, identity, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	_, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	ca, err := ssh.NewSignerFromKey(key)
	if err != nil {
		t.Fatal(err)
	}
	token := strings.Repeat("a", 43)
	server := httptest.NewTLSServer(http.HandlerFunc(func(out http.ResponseWriter, req *http.Request) {
		if req.Method != "POST" || req.URL.Path != "/connect/operator-claim" || req.ContentLength <= 0 {
			t.Error("claim request does not use the existing HTTP contract")
			out.WriteHeader(400)
			return
		}
		var value map[string]string
		if err := json.NewDecoder(req.Body).Decode(&value); err != nil || value["id"] != testID || value["token"] != token {
			t.Error("invalid claim body")
			out.WriteHeader(400)
			return
		}
		public, _, _, _, err := ssh.ParseAuthorizedKey([]byte(value["public_key"]))
		if err != nil {
			t.Error(err)
			out.WriteHeader(400)
			return
		}
		cert := ssh.Certificate{
			Key: public, CertType: ssh.UserCert, ValidPrincipals: []string{testID},
			ValidBefore: ssh.CertTimeInfinity,
		}
		if err := cert.SignCert(rand.Reader, ca); err != nil {
			t.Error(err)
			out.WriteHeader(500)
			return
		}
		fmt.Fprintln(out, string(mustJSON(t, credential{
			ID: testID, Host: "edge.example", Port: 2222, User: "tsuite-operator",
			Certificate: string(ssh.MarshalAuthorizedKey(&cert)),
			KnownHosts:  "[edge.example]:2222 " + string(ssh.MarshalAuthorizedKey(ca.PublicKey())),
		})))
	}))
	defer server.Close()
	creds, err := claim(context.Background(), server.Client(), grant{testID, token, server.URL + "/connect"}, identity)
	if err != nil || creds.ID != testID {
		t.Fatalf("claim = %v, %v", creds.ID, err)
	}
}

func mustJSON(t *testing.T, value any) []byte {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Error(err)
	}
	return data
}

func TestGrantRejectsUnsafeURLs(t *testing.T) {
	for _, raw := range []string{
		"http://edge.example/connect", "https://alice@edge.example/connect",
		"https://edge.example/connect?leak=", "https://edge.example/connect#secret",
		"https://edge.example/connect/", "https://edge.example/%63onnect",
	} {
		t.Run(raw, func(t *testing.T) {
			if _, err := grantURL(grant{testID, strings.Repeat("a", 43), raw}); err == nil {
				t.Fatal("accepted unsafe grant URL")
			}
		})
	}
}

func TestClaimReturnsDiagnostic(t *testing.T) {
	_, identity, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewTLSServer(http.HandlerFunc(func(out http.ResponseWriter, req *http.Request) {
		out.WriteHeader(http.StatusConflict)
		fmt.Fprintln(out, "{\"error\":{\"code\":\"claim_already_consumed\",\"message\":\"Already claimed\",\"request_id\":\"012345abcdef\"}}")
	}))
	defer server.Close()
	_, err = claim(context.Background(), server.Client(), grant{testID, strings.Repeat("a", 43), server.URL + "/connect"}, identity)
	if err == nil || !strings.Contains(err.Error(), "claim_already_consumed") || !strings.Contains(err.Error(), "012345abcdef") {
		t.Fatalf("missing structured diagnostic: %v", err)
	}
}

func TestSessionPhases(t *testing.T) {
	online := true
	for _, value := range []struct {
		status    string
		reachable *bool
		expected  string
	}{
		{"issued", nil, "waiting_for_customer"}, {"enrolled", nil, "waiting_for_tunnel"},
		{"enrolled", &online, "connected"}, {"revoking", &online, "ended"},
	} {
		session := remoteSession{Status: value.status, Reachable: value.reachable, ExpiresAt: time.Now().Unix() + 60}
		if actual := session.phase(); actual != value.expected {
			t.Errorf("%v phase = %s, want %s", value.status, actual, value.expected)
		}
	}
}

func TestCredentialStorageKeepsOnlyLatestCredential(t *testing.T) {
	folder := filepath.Join(t.TempDir(), testID)
	if err := ensurePrivateDirectory(folder); err != nil {
		t.Fatal(err)
	}
	for _, host := range []string{"old.example", "latest.example"} {
		if err := saveCredential(folder, credential{ID: testID, Host: host}); err != nil {
			t.Fatal(err)
		}
	}
	actual, err := loadCredential(folder)
	if err != nil || actual.Host != "latest.example" {
		t.Fatalf("stored credential = %s, %v", actual.Host, err)
	}
	if err := checkPrivate(filepath.Join(folder, "credential.json"), false); err != nil {
		t.Fatal(err)
	}
	if entries, err := os.ReadDir(folder); err != nil || len(entries) != 1 {
		t.Fatalf("unexpected credential files: %v, %v", entries, err)
	}
}
