package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
)

func ensurePrivateDirectory(path string) error {
	err := os.Mkdir(path, 0700)
	if err == nil {
		if err := setPrivate(path, true); err != nil {
			os.Remove(path)
			return err
		}
	} else if !os.IsExist(err) {
		return err
	}
	return checkPrivate(path, true)
}

func sessionFolder(id string, create bool) (string, error) {
	if id != "" && !sessionID.MatchString(id) {
		return "", errors.New("invalid session ID")
	}
	config, err := os.UserConfigDir()
	if err != nil {
		return "", err
	}
	if create {
		if err := os.MkdirAll(config, 0700); err != nil {
			return "", err
		}
	}
	if err := checkPath(config); err != nil {
		return "", err
	}
	root := filepath.Join(config, "tsuite-ctl")
	if create {
		err = ensurePrivateDirectory(root)
	} else {
		err = checkPrivate(root, true)
	}
	if err != nil {
		return "", err
	}
	if id == "" {
		entries, err := os.ReadDir(root)
		if err != nil {
			return "", err
		}
		for _, entry := range entries {
			if !entry.IsDir() || !sessionID.MatchString(entry.Name()) {
				continue
			}
			if _, err := os.Lstat(filepath.Join(root, entry.Name(), "credential.json")); err != nil {
				continue
			}
			if id != "" {
				return "", errors.New("multiple credentials exist. Specify --resume SESSION_ID")
			}
			id = entry.Name()
		}
		if id == "" {
			return "", errors.New("no local credentials. Run tsuite-ctl claim")
		}
	}
	folder := filepath.Join(root, id)
	if create {
		err = ensurePrivateDirectory(folder)
	} else {
		err = checkPrivate(folder, true)
	}
	return folder, err
}

func checkPath(path string) error {
	for {
		if err := checkOrdinary(path, true); err != nil {
			return err
		}
		parent := filepath.Dir(path)
		if parent == path {
			return nil
		}
		path = parent
	}
}

func saveCredential(root string, value credential) error {
	output, err := os.CreateTemp(root, ".credential-")
	if err != nil {
		return err
	}
	defer os.Remove(output.Name())
	if err := setPrivate(output.Name(), false); err != nil {
		output.Close()
		return err
	}
	err = json.NewEncoder(output).Encode(value)
	if err == nil {
		err = output.Sync()
	}
	if closed := output.Close(); err == nil {
		err = closed
	}
	if err != nil {
		return err
	}
	return os.Rename(output.Name(), filepath.Join(root, "credential.json"))
}

func loadCredential(root string) (credential, error) {
	var value credential
	path := filepath.Join(root, "credential.json")
	if err := checkPrivate(path, false); err != nil {
		return value, err
	}
	input, err := os.Open(path)
	if err != nil {
		return value, err
	}
	defer input.Close()
	if err := readJSON(input, 65536, &value); err != nil || value.ID != filepath.Base(root) {
		return credential{}, fmt.Errorf("invalid credentials for session %s", filepath.Base(root))
	}
	value.localRoot = root
	return value, nil
}

func claimLock(root string) (func(), error) {
	path := filepath.Join(root, ".lock")
	file, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	if err := lockFile(file); err != nil {
		file.Close()
		return nil, fmt.Errorf("another operation is using these credentials: %w", err)
	}
	return func() { file.Close() }, nil
}

func customerPin(root, pin string, remember bool) error {
	if root == "" {
		return nil
	}
	path := filepath.Join(root, "customer_host_key")
	err := checkPrivate(path, false)
	if err == nil {
		data, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		if string(data) != pin {
			return errors.New("customer host key differs from the previously authenticated key")
		}
		return nil
	}
	if !os.IsNotExist(err) {
		return err
	}
	if !remember {
		return nil
	}
	file, err := os.CreateTemp(root, ".customer-pin-")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	err = setPrivate(file.Name(), false)
	if err == nil {
		_, err = file.WriteString(pin)
	}
	if closed := file.Close(); err == nil {
		err = closed
	}
	if err != nil {
		return err
	}
	if err := os.Link(file.Name(), path); err != nil {
		if os.IsExist(err) {
			return customerPin(root, pin, false)
		}
		return err
	}
	return nil
}
