package main

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
	"unicode/utf16"

	"golang.org/x/crypto/ssh"
	"golang.org/x/crypto/ssh/knownhosts"
	"golang.org/x/term"
)

type remoteSession struct {
	ID                  string `json:"id"`
	Status              string `json:"status"`
	Platform            string `json:"platform"`
	ExpiresAt           int64  `json:"expires_at"`
	Reachable           *bool  `json:"tunnel_reachable"`
	RemotePort          int    `json:"remote_port"`
	CustomerHostKey     string `json:"customer_host_key"`
	CustomerUser        string `json:"customer_ssh_user"`
	CustomerTokenExpiry int64  `json:"token_expires_at"`
}

func (r remoteSession) phase() string {
	if r.ExpiresAt <= time.Now().Unix() {
		return "ended"
	}
	switch r.Status {
	case "issued":
		if r.CustomerTokenExpiry > 0 && r.CustomerTokenExpiry <= time.Now().Unix() {
			return "ended"
		}
		return "waiting_for_customer"
	case "enrolled":
		if r.Reachable != nil && *r.Reachable {
			return "connected"
		}
		return "waiting_for_tunnel"
	default:
		return "ended"
	}
}

var (
	edgeUser   = regexp.MustCompile("^[a-z_][a-z0-9_-]{0,31}$")
	unsafeUser = regexp.MustCompile("[\\x00-\\x1f\\x7f'\"\\x60;&<>|(){}$\\\\*/?\\[\\]!]|(^|\\s)-")
)

func pinnedEdgeKey(known, address string) (ssh.HostKeyCallback, error) {
	expected := knownhosts.Normalize(address)
	for line := range strings.SplitSeq(known, "\n") {
		if line = strings.TrimSpace(line); line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		kind, hosts, key, _, _, err := ssh.ParseKnownHosts([]byte(line))
		if err != nil || kind != "" {
			continue
		}
		for _, host := range hosts {
			if host == expected {
				return ssh.FixedHostKey(key), nil
			}
		}
	}
	return nil, errors.New("no pinned Edge host key matches the claim")
}

func (c credential) edgeConfig() (*ssh.ClientConfig, string, error) {
	address := net.JoinHostPort(c.Host, strconv.Itoa(c.Port))
	if !sessionID.MatchString(c.ID) || !hostFormat.MatchString(c.Host) || !edgeUser.MatchString(c.User) ||
		c.Port < 1 || c.Port > 65535 || len(c.PrivateKey) != ed25519.PrivateKeySize {
		return nil, "", errors.New("invalid Edge credential")
	}
	key, _, _, rest, err := ssh.ParseAuthorizedKey([]byte(c.Certificate))
	cert, ok := key.(*ssh.Certificate)
	if err != nil || !ok || len(bytes.TrimSpace(rest)) != 0 || cert.CertType != ssh.UserCert ||
		len(cert.ValidPrincipals) != 1 || cert.ValidPrincipals[0] != c.ID {
		return nil, "", errors.New("invalid session certificate")
	}
	signer, err := ssh.NewSignerFromKey(ed25519.PrivateKey(c.PrivateKey))
	if err != nil {
		return nil, "", err
	}
	withCertificate, err := ssh.NewCertSigner(cert, signer)
	if err != nil {
		return nil, "", err
	}
	pin, err := pinnedEdgeKey(c.KnownHosts, address)
	if err != nil {
		return nil, "", err
	}
	return &ssh.ClientConfig{User: c.User, Auth: []ssh.AuthMethod{ssh.PublicKeys(withCertificate)}, HostKeyCallback: pin}, address, nil
}

type edgeConnection struct {
	client *ssh.Client
	conn   net.Conn
	cancel func() bool
}

func (edge *edgeConnection) close() {
	edge.cancel()
	edge.conn.Close()
	edge.client.Close()
}

func (c credential) dialEdge(ctx context.Context) (*edgeConnection, error) {
	config, address, err := c.edgeConfig()
	if err != nil {
		return nil, err
	}
	dialer := net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}
	network, err := dialer.DialContext(ctx, "tcp", address)
	if err != nil {
		return nil, err
	}
	stop := context.AfterFunc(ctx, func() { network.Close() })
	network.SetDeadline(time.Now().Add(10 * time.Second))
	connection, channels, requests, err := ssh.NewClientConn(network, address, config)
	if err != nil {
		stop()
		network.Close()
		return nil, fmt.Errorf("Edge SSH: %w", err)
	}
	return &edgeConnection{ssh.NewClient(connection, channels, requests), network, stop}, nil
}

type limitedOutput struct {
	bytes.Buffer
}

func (output *limitedOutput) Write(p []byte) (int, error) {
	const limit = 65536
	if len(p) > limit-output.Len() {
		return 0, errors.New("SSH response exceeds size limit")
	}
	return output.Buffer.Write(p)
}

func (c credential) edgeCommand(ctx context.Context, action string, cleanupReported bool) ([]byte, error) {
	edge, err := c.dialEdge(ctx)
	if err != nil {
		return nil, err
	}
	defer edge.close()
	edge.conn.SetDeadline(time.Now().Add(12 * time.Second))
	session, err := edge.client.NewSession()
	if err != nil {
		return nil, err
	}
	defer session.Close()
	if cleanupReported {
		if err := session.Setenv("TSUITE_CLIENT_CLEANUP_REPORTED", "1"); err != nil {
			return nil, fmt.Errorf("Edge does not support cleanup reporting: %w", err)
		}
	}
	var output limitedOutput
	// Use a writer-only view so io.Copy cannot call bytes.Buffer.ReadFrom.
	session.Stdout = struct{ io.Writer }{&output}
	session.Stderr = io.Discard
	if err := session.Run(action + " " + c.ID); err != nil {
		return nil, err
	}
	return output.Bytes(), nil
}

func (c credential) status(ctx context.Context) (remoteSession, error) {
	var remote remoteSession
	output, err := c.edgeCommand(ctx, "show", false)
	if err != nil {
		return remote, fmt.Errorf("cannot read bound session status. Check the web console: %w", err)
	}
	if err := readJSON(bytes.NewReader(output), 65536, &remote); err != nil ||
		remote.ID != c.ID || remote.ExpiresAt <= 0 {
		return remote, errors.New("invalid Edge session status")
	}
	switch remote.Status {
	case "issued", "enrolled", "revoking", "closed", "expired":
		return remote, nil
	default:
		return remote, errors.New("invalid Edge session state")
	}
}

func (c credential) waitForCustomer(ctx context.Context) (remoteSession, error) {
	var previous string
	for {
		remote, err := c.status(ctx)
		if ctx.Err() != nil {
			return remote, fmt.Errorf("wait ended. Credentials retained. Retry with --resume %s: %w", c.ID, ctx.Err())
		}
		if err != nil {
			return remote, err
		}
		phase := remote.phase()
		if phase != previous {
			fmt.Fprintln(os.Stderr, phase)
			previous = phase
		}
		switch phase {
		case "connected":
			return remote, nil
		case "ended":
			return remote, errors.New("session has ended. Check the web console")
		}
		select {
		case <-ctx.Done():
			return remote, fmt.Errorf("wait ended. Credentials retained. Retry with --resume %s: %w", c.ID, ctx.Err())
		case <-time.After(2 * time.Second):
		}
	}
}

type proxyConnection struct {
	io.Reader
	io.WriteCloser
	channel *ssh.Session
	net.Conn
}

func (connection *proxyConnection) Read(p []byte) (int, error) {
	return connection.Reader.Read(p)
}

func (connection *proxyConnection) Write(p []byte) (int, error) {
	return connection.WriteCloser.Write(p)
}

func (connection *proxyConnection) Close() error {
	connection.WriteCloser.Close()
	return connection.channel.Close()
}

func customerUser(remote remoteSession) (string, error) {
	if remote.CustomerUser == "" {
		return "tsuite-ops-" + remote.ID[:8], nil
	}
	user := remote.CustomerUser
	if remote.Platform != "windows" || len(user) > 256 || strings.TrimSpace(user) != user || unsafeUser.MatchString(user) {
		return "", errors.New("invalid customer SSH user")
	}
	if name, domain, found := strings.Cut(user, "@"); found && (name == "" || !hostFormat.MatchString(domain)) {
		return "", errors.New("invalid customer SSH UPN")
	}
	return user, nil
}

func (c credential) dialCustomer(ctx context.Context, remote remoteSession) (*ssh.Client, *edgeConnection, error) {
	if remote.phase() != "connected" || remote.RemotePort < 1024 || remote.RemotePort > 65535 ||
		(remote.Platform != "windows" && remote.Platform != "linux") {
		return nil, nil, errors.New("customer is unavailable")
	}
	pin, _, _, rest, err := ssh.ParseAuthorizedKey([]byte(remote.CustomerHostKey))
	if err != nil || len(bytes.TrimSpace(rest)) != 0 || (pin.Type() != ssh.KeyAlgoED25519 && pin.Type() != ssh.KeyAlgoECDSA256) {
		return nil, nil, errors.New("invalid customer host key")
	}
	canonicalPin := fmt.Sprintf("%d %s", remote.RemotePort, ssh.MarshalAuthorizedKey(pin))
	if err := customerPin(c.localRoot, canonicalPin, false); err != nil {
		return nil, nil, err
	}

	user, err := customerUser(remote)
	if err != nil {
		return nil, nil, err
	}
	config, _, err := c.edgeConfig()
	if err != nil {
		return nil, nil, err
	}
	config.User = user
	config.HostKeyCallback = ssh.FixedHostKey(pin)
	edge, err := c.dialEdge(ctx)
	if err != nil {
		return nil, nil, err
	}
	client, err := edge.openCustomer(config, remote)
	if err != nil {
		edge.close()
		return nil, nil, err
	}
	if err := customerPin(c.localRoot, canonicalPin, true); err != nil {
		client.Close()
		edge.close()
		return nil, nil, err
	}
	return client, edge, nil
}

func (edge *edgeConnection) openCustomer(config *ssh.ClientConfig, remote remoteSession) (*ssh.Client, error) {
	edge.conn.SetDeadline(time.Now().Add(15 * time.Second))
	channel, err := edge.client.NewSession()
	if err != nil {
		return nil, err
	}
	input, err := channel.StdinPipe()
	if err != nil {
		channel.Close()
		return nil, err
	}
	output, err := channel.StdoutPipe()
	if err != nil {
		channel.Close()
		return nil, err
	}
	channel.Stderr = io.Discard
	if err := channel.Start("proxy " + remote.ID); err != nil {
		channel.Close()
		return nil, err
	}
	proxy := &proxyConnection{Reader: output, WriteCloser: input, channel: channel, Conn: edge.conn}
	address := net.JoinHostPort("127.0.0.1", strconv.Itoa(remote.RemotePort))
	connection, channels, requests, err := ssh.NewClientConn(proxy, address, config)
	if err != nil {
		return nil, fmt.Errorf("customer SSH: %w", err)
	}
	return ssh.NewClient(connection, channels, requests), nil
}

func powershell(command string) string {
	units := utf16.Encode([]rune(command))
	raw := make([]byte, 2*len(units))
	for i, unit := range units {
		raw[2*i], raw[2*i+1] = byte(unit), byte(unit>>8)
	}
	return "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + base64.StdEncoding.EncodeToString(raw)
}

func customerAction(remote remoteSession, action string) string {
	if remote.Platform == "windows" {
		mode := "Activity"
		if action == "close" {
			mode = "Close"
		}
		return powershell(fmt.Sprintf("& (Join-Path $env:ProgramData 'TSuiteSupport/%s/client.ps1') -Mode %s -SessionId '%s'", remote.ID, mode, remote.ID))
	}
	return "sudo -n /usr/local/sbin/tsuite-support-client " + action
}

func (c credential) customerAction(ctx context.Context, remote remoteSession, action string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	client, edge, err := c.dialCustomer(ctx, remote)
	if err != nil {
		return nil, err
	}
	defer edge.close()
	defer client.Close()
	session, err := client.NewSession()
	if err != nil {
		return nil, err
	}
	var output limitedOutput
	session.Stdout = struct{ io.Writer }{&output}
	session.Stderr = io.Discard
	err = session.Run(customerAction(remote, action))
	return output.Bytes(), err
}

func (c credential) closeSession(ctx context.Context) error {
	remote, err := c.status(ctx)
	if err != nil {
		return err
	}
	switch remote.Status {
	case "closed", "expired":
		return nil
	case "issued":
	case "enrolled":
		output, _ := c.customerAction(ctx, remote, "close")
		marker := "cleanup-scheduled:" + c.ID
		confirmed := false
		for line := range strings.SplitSeq(string(output), "\n") {
			confirmed = confirmed || strings.TrimSpace(line) == marker
		}
		if !confirmed {
			return errors.New("customer cleanup was not confirmed. Use the web console to retry or force close")
		}
	default:
		return errors.New("session is already being revoked. Check the web console")
	}
	if _, err := c.edgeCommand(ctx, "close", remote.Status == "enrolled"); err != nil {
		return fmt.Errorf("close outcome could not be confirmed; credentials retained. Check the web console: %w", err)
	}
	return nil
}

type activityReader struct {
	reader    io.Reader
	lastInput *atomic.Int64
}

func (reader activityReader) Read(p []byte) (int, error) {
	n, err := reader.reader.Read(p)
	if n > 0 {
		reader.lastInput.Store(time.Now().UnixNano())
	}
	return n, err
}

func (c credential) reportActivity(ctx context.Context, remote remoteSession, lastInput *atomic.Int64) {
	tick := time.NewTicker(15 * time.Second)
	defer tick.Stop()
	var reported int64
	for {
		observed := lastInput.Load()
		if observed > reported && time.Since(time.Unix(0, observed)) <= 30*time.Second {
			if _, err := c.customerAction(ctx, remote, "activity"); err == nil {
				reported = observed
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		}
	}
}

func resizeTerminal(ctx context.Context, sshSession *ssh.Session, fd int, width, height int) {
	timer := time.NewTicker(time.Second)
	defer timer.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-timer.C:
			nextWidth, nextHeight, err := term.GetSize(fd)
			if err == nil && (width != nextWidth || height != nextHeight) {
				sshSession.WindowChange(nextHeight, nextWidth)
				width, height = nextWidth, nextHeight
			}
		}
	}
}

func (c credential) connect(ctx context.Context, remote remoteSession, command string) error {
	client, edge, err := c.dialCustomer(ctx, remote)
	if err != nil {
		return err
	}
	defer edge.close()
	defer client.Close()
	session, err := client.NewSession()
	if err != nil {
		return err
	}
	defer session.Close()
	session.Stdout = os.Stdout
	session.Stderr = os.Stderr
	input, err := session.StdinPipe()
	if err != nil {
		return err
	}
	defer input.Close()
	activity, cancel := context.WithCancel(ctx)
	defer cancel()
	var lastInput atomic.Int64
	if command == "" {
		fd, screen := int(os.Stdin.Fd()), int(os.Stdout.Fd())
		if !term.IsTerminal(fd) || !term.IsTerminal(screen) {
			return errors.New("shell requires a terminal; use exec --command for piped input")
		}
		width, height, err := term.GetSize(screen)
		if err != nil {
			return err
		}
		if err := session.RequestPty("xterm-256color", height, width, ssh.TerminalModes{
			ssh.ECHO: 1, ssh.TTY_OP_ISPEED: 38400, ssh.TTY_OP_OSPEED: 38400,
		}); err != nil {
			return err
		}
		old, err := term.MakeRaw(fd)
		if err != nil {
			return err
		}
		defer term.Restore(fd, old)
		restoreOutput := prepareTerminalOutput()
		defer restoreOutput()
		if err := session.Shell(); err != nil {
			return err
		}
		go resizeTerminal(activity, session, screen, width, height)
	} else {
		if remote.Platform == "windows" {
			command = powershell(command)
		}
		if err := session.Start(command); err != nil {
			return err
		}
		lastInput.Store(time.Now().UnixNano())
	}
	edge.conn.SetDeadline(time.Time{})
	go func() {
		io.Copy(input, activityReader{os.Stdin, &lastInput})
		input.Close()
	}()
	go c.reportActivity(activity, remote, &lastInput)
	return session.Wait()
}
