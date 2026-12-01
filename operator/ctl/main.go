package main

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"golang.org/x/crypto/ssh"
)

var (
	sessionID   = regexp.MustCompile("^[a-f0-9]{12}$")
	tokenFormat = regexp.MustCompile("^[A-Za-z0-9_-]{43}$")
	hostFormat  = regexp.MustCompile("^[A-Za-z0-9.-]+$")
)

type grant struct {
	ID    string `json:"id"`
	Token string `json:"token"`
	URL   string `json:"url"`
}

type credential struct {
	ID          string `json:"id"`
	Host        string `json:"host"`
	User        string `json:"user"`
	Port        int    `json:"port"`
	Certificate string `json:"certificate"`
	KnownHosts  string `json:"known_hosts"`
	PrivateKey  []byte `json:"private_key"`
	localRoot   string
}

type claimError struct {
	Code      string `json:"code"`
	Message   string `json:"message"`
	RequestID string `json:"request_id"`
}

func readJSON(reader io.Reader, limit int64, dst any) error {
	body, err := io.ReadAll(io.LimitReader(reader, limit+1))
	if err != nil {
		return err
	}
	if int64(len(body)) > limit {
		return errors.New("JSON exceeds size limit")
	}
	return json.Unmarshal(body, dst)
}

func grantURL(value grant) (*url.URL, error) {
	target, err := url.Parse(value.URL)
	if err != nil || target.Scheme != "https" || !hostFormat.MatchString(target.Hostname()) ||
		target.User != nil || target.RawQuery != "" || target.ForceQuery || target.Fragment != "" ||
		(target.EscapedPath() != "/connect" && target.EscapedPath() != "/support") ||
		!sessionID.MatchString(value.ID) || !tokenFormat.MatchString(value.Token) {
		return nil, errors.New("invalid operator grant")
	}
	target.Path += "/operator-claim"
	return target, nil
}

func claim(ctx context.Context, client *http.Client, value grant, key ed25519.PrivateKey) (credential, error) {
	var result credential
	target, err := grantURL(value)
	if err != nil {
		return result, err
	}
	publicKey, err := ssh.NewPublicKey(key.Public())
	if err != nil {
		return result, err
	}
	payload, err := json.Marshal(map[string]string{
		"id": value.ID, "token": value.Token, "public_key": strings.TrimSpace(string(ssh.MarshalAuthorizedKey(publicKey))),
	})
	if err != nil {
		return result, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, target.String(), bytes.NewReader(payload))
	if err != nil {
		return result, err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		return result, fmt.Errorf("claim request failed: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		var failure struct {
			Error claimError `json:"error"`
		}
		if err := readJSON(resp.Body, 32768, &failure); err != nil || failure.Error.Code == "" {
			return result, fmt.Errorf("claim failed (HTTP %d)", resp.StatusCode)
		}
		return result, fmt.Errorf("%s: %s (request_id %s)", failure.Error.Code, failure.Error.Message, failure.Error.RequestID)
	}
	if err := readJSON(resp.Body, 32768, &result); err != nil || result.ID != value.ID {
		return credential{}, errors.New("invalid operator claim response")
	}
	result.PrivateKey = key
	if _, _, err := result.edgeConfig(); err != nil {
		return credential{}, err
	}
	return result, nil
}

func runClaim(ctx context.Context, args []string) error {
	if len(args) != 0 {
		return errors.New("claim takes grant JSON on stdin or TSUITE_CTL_GRANT")
	}
	var value grant
	var err error
	if raw, ok := os.LookupEnv("TSUITE_CTL_GRANT"); ok {
		os.Unsetenv("TSUITE_CTL_GRANT")
		if len(raw) > 8192 {
			return errors.New("grant exceeds size limit")
		}
		err = json.Unmarshal([]byte(raw), &value)
	} else {
		err = readJSON(os.Stdin, 8192, &value)
	}
	if err != nil {
		return errors.New("invalid grant JSON")
	}
	if _, err := grantURL(value); err != nil {
		return err
	}
	root, err := sessionFolder(value.ID, true)
	if err != nil {
		return err
	}
	unlock, err := claimLock(root)
	if err != nil {
		return err
	}
	defer unlock()
	_, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return err
	}
	client := &http.Client{
		Timeout:       32 * time.Second,
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse },
	}
	result, err := claim(ctx, client, value, key)
	if err != nil {
		return err
	}
	if err := saveCredential(root, result); err != nil {
		return fmt.Errorf("grant was claimed, but could not save credentials. Reissue from the console: %w", err)
	}
	fmt.Fprintf(os.Stderr, "Grant claimed. Check with tsuite-ctl status --resume %s\n", result.ID)
	return nil
}

func run(ctx context.Context, args []string) error {
	if len(args) == 0 {
		return errors.New("usage: tsuite-ctl claim|status|exec|shell|close")
	}
	action := args[0]
	if action == "claim" {
		return runClaim(ctx, args[1:])
	}
	if action != "status" && action != "exec" && action != "shell" && action != "close" {
		return errors.New("usage: tsuite-ctl claim|status|exec|shell|close")
	}
	options := flag.NewFlagSet(action, flag.ContinueOnError)
	options.SetOutput(io.Discard)
	id := options.String("resume", "", "bound session ID")
	command := options.String("command", "", "remote shell command")
	wait := options.Duration("wait-timeout", 5*time.Minute, "time to wait for customer")
	if err := options.Parse(args[1:]); err != nil {
		return err
	}
	if options.NArg() != 0 || *wait <= 0 || (action == "exec") != (*command != "") {
		return errors.New("use --resume ID, and specify --command only for exec")
	}
	root, err := sessionFolder(*id, false)
	if err != nil {
		return err
	}
	if action == "close" {
		unlock, err := claimLock(root)
		if err != nil {
			return err
		}
		defer unlock()
	}
	settings, err := loadCredential(root)
	if err != nil {
		return err
	}
	switch action {
	case "status":
		remote, err := settings.status(ctx)
		if err != nil {
			return err
		}
		return json.NewEncoder(os.Stdout).Encode(map[string]any{
			"id": settings.ID, "claimed": true, "status": remote.Status,
			"phase": remote.phase(), "tunnel_reachable": remote.Reachable, "expires_at": remote.ExpiresAt,
		})
	case "close":
		if err := settings.closeSession(ctx); err != nil {
			return err
		}
		if err := os.Remove(filepath.Join(root, "credential.json")); err != nil {
			return fmt.Errorf("remote session closed, but local credential removal failed: %w", err)
		}
		fmt.Fprintln(os.Stderr, "Session closed. Local credentials removed.")
		return nil
	default:
		waitContext, cancel := context.WithTimeout(ctx, *wait)
		remote, err := settings.waitForCustomer(waitContext)
		cancel()
		if err != nil {
			return err
		}
		return settings.connect(ctx, remote, *command)
	}
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()
	err := run(ctx, os.Args[1:])
	var exit *ssh.ExitError
	switch {
	case err == nil:
	case errors.As(err, &exit) && exit.ExitStatus() >= 0:
		os.Exit(exit.ExitStatus())
	default:
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
