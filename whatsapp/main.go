// wa-bridge: the WhatsApp half of bluebubble.py.
//
// It pairs once as a WhatsApp linked device (like WhatsApp Web) using the
// whatsmeow library, then sends text and files to a chat ID. Chat lookup by
// name, approval and logging live in bluebubble.py; this program only talks to
// WhatsApp.
//
//	wa-bridge link [--phone +15551234567]   pair (QR in the terminal, or a pairing code)
//	wa-bridge status                        is this machine linked, and as whom
//	wa-bridge send --to JID [--text T] [--file PATH]...
//	wa-bridge logout                        unlink this device
//
// send prints one JSON object per message: {"item","status":"sent","id","timestamp"}
// or {"item","status":"failed","error"}. It stops at the first failure.
// Exit codes: 0 all sent, 1 a send failed, 2 usage, 3 not linked.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"

	"github.com/mdp/qrterminal/v3"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/store/sqlstore"
	"go.mau.fi/whatsmeow/types"
	waLog "go.mau.fi/whatsmeow/util/log"
	"google.golang.org/protobuf/proto"
	"rsc.io/qr"

	_ "github.com/mattn/go-sqlite3"
)

const (
	exitFailed    = 1
	exitUsage     = 2
	exitNotLinked = 3
)

// ---------- targets ----------

var phoneChars = regexp.MustCompile(`^\+?[0-9 ()\-.]+$`)

// parseTarget turns a chat ID or phone number into the JID to send to.
func parseTarget(s string) (types.JID, error) {
	s = strings.TrimSpace(s)
	if strings.Contains(s, "@") {
		jid, err := types.ParseJID(s)
		if err != nil {
			return types.JID{}, err
		}
		switch jid.Server {
		case types.GroupServer, types.HiddenUserServer:
		case types.DefaultUserServer:
			if jid.User == "0" {
				return types.JID{}, errors.New("that is WhatsApp's own account")
			}
		default:
			return types.JID{}, fmt.Errorf("can't send to %s chats", jid.Server)
		}
		if jid.User == "" {
			return types.JID{}, errors.New("empty chat ID")
		}
		return jid, nil
	}
	if !phoneChars.MatchString(s) {
		return types.JID{}, fmt.Errorf("%q is not a chat ID or phone number", s)
	}
	digits := regexp.MustCompile(`\D`).ReplaceAllString(s, "")
	if len(digits) < 7 || len(digits) > 15 {
		return types.JID{}, fmt.Errorf("%q is not a full international phone number", s)
	}
	return types.NewJID(digits, types.DefaultUserServer), nil
}

// ---------- media ----------

type mediaKind int

const (
	kindDocument mediaKind = iota
	kindImage
	kindVideo
	kindAudio
)

func (k mediaKind) String() string {
	return [...]string{"document", "image", "video", "audio"}[k]
}

var extMime = map[string]string{
	".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
	".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
	".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg",
	".pdf": "application/pdf",
}

// classify picks how WhatsApp should show a file. Only formats WhatsApp plays
// inline become images, videos or audio; anything else goes as a document.
func classify(name string, head []byte) (mediaKind, string) {
	mime, ok := extMime[strings.ToLower(filepath.Ext(name))]
	if !ok {
		mime = http.DetectContentType(head)
	}
	switch mime {
	case "image/jpeg", "image/png":
		return kindImage, mime
	case "video/mp4":
		return kindVideo, mime
	case "audio/mpeg", "audio/mp4", "audio/aac", "audio/ogg":
		return kindAudio, mime
	}
	return kindDocument, mime
}

var uploadType = map[mediaKind]whatsmeow.MediaType{
	kindDocument: whatsmeow.MediaDocument, kindImage: whatsmeow.MediaImage,
	kindVideo: whatsmeow.MediaVideo, kindAudio: whatsmeow.MediaAudio,
}

func buildMediaMessage(kind mediaKind, mime, fileName, caption string, up whatsmeow.UploadResponse) *waE2E.Message {
	var cap *string
	if caption != "" {
		cap = proto.String(caption)
	}
	switch kind {
	case kindImage:
		return &waE2E.Message{ImageMessage: &waE2E.ImageMessage{
			Caption: cap, Mimetype: proto.String(mime), URL: &up.URL, DirectPath: &up.DirectPath,
			MediaKey: up.MediaKey, FileEncSHA256: up.FileEncSHA256, FileSHA256: up.FileSHA256, FileLength: &up.FileLength}}
	case kindVideo:
		return &waE2E.Message{VideoMessage: &waE2E.VideoMessage{
			Caption: cap, Mimetype: proto.String(mime), URL: &up.URL, DirectPath: &up.DirectPath,
			MediaKey: up.MediaKey, FileEncSHA256: up.FileEncSHA256, FileSHA256: up.FileSHA256, FileLength: &up.FileLength}}
	case kindAudio: // audio messages have no caption
		return &waE2E.Message{AudioMessage: &waE2E.AudioMessage{
			Mimetype: proto.String(mime), PTT: proto.Bool(false), URL: &up.URL, DirectPath: &up.DirectPath,
			MediaKey: up.MediaKey, FileEncSHA256: up.FileEncSHA256, FileSHA256: up.FileSHA256, FileLength: &up.FileLength}}
	}
	return &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{
		Caption: cap, Mimetype: proto.String(mime), FileName: proto.String(fileName), Title: proto.String(fileName),
		URL: &up.URL, DirectPath: &up.DirectPath,
		MediaKey: up.MediaKey, FileEncSHA256: up.FileEncSHA256, FileSHA256: up.FileSHA256, FileLength: &up.FileLength}}
}

// ---------- sending ----------

type item struct {
	Text    string // a text message, or
	Path    string // a file, with an optional caption
	Caption string
}

// plan turns text plus files into messages. With files, the text becomes the
// first file's caption, the way people post a video with a line under it.
func plan(text string, files []string) []item {
	if len(files) == 0 {
		if strings.TrimSpace(text) == "" {
			return nil
		}
		return []item{{Text: text}}
	}
	out := make([]item, len(files))
	for i, f := range files {
		out[i] = item{Path: f}
	}
	out[0].Caption = text
	return out
}

type result struct {
	Item      string `json:"item"`
	Kind      string `json:"kind,omitempty"`
	Status    string `json:"status"`
	ID        string `json:"id,omitempty"`
	Timestamp string `json:"timestamp,omitempty"`
	Error     string `json:"error,omitempty"`
}

type sender interface {
	Upload(ctx context.Context, data []byte, mt whatsmeow.MediaType) (whatsmeow.UploadResponse, error)
	SendMessage(ctx context.Context, to types.JID, m *waE2E.Message, extra ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error)
}

func buildItem(ctx context.Context, s sender, it item) (*waE2E.Message, string, error) {
	if it.Path == "" {
		return &waE2E.Message{Conversation: proto.String(it.Text)}, "text", nil
	}
	data, err := os.ReadFile(it.Path)
	if err != nil {
		return nil, "", err
	}
	name := filepath.Base(it.Path)
	kind, mime := classify(name, data[:min(len(data), 512)])
	up, err := s.Upload(ctx, data, uploadType[kind])
	if err != nil {
		return nil, kind.String(), fmt.Errorf("upload: %w", err)
	}
	return buildMediaMessage(kind, mime, name, it.Caption, up), kind.String(), nil
}

// deliver sends each item in order, prints a JSON line per item, and stops at
// the first failure so nothing is sent twice on a retry. It reports success.
func deliver(ctx context.Context, s sender, to types.JID, items []item, w io.Writer) bool {
	enc := json.NewEncoder(w)
	for _, it := range items {
		r := result{Item: "text"}
		if it.Path != "" {
			r.Item = filepath.Base(it.Path)
		}
		msg, kind, err := buildItem(ctx, s, it)
		r.Kind = kind
		var resp whatsmeow.SendResponse
		if err == nil {
			resp, err = s.SendMessage(ctx, to, msg)
		}
		if err != nil {
			r.Status, r.Error = "failed", err.Error()
			enc.Encode(r)
			return false
		}
		r.Status, r.ID, r.Timestamp = "sent", resp.ID, resp.Timestamp.UTC().Format(time.RFC3339)
		enc.Encode(r)
	}
	return true
}

// ---------- session ----------

func sessionPath() string {
	if p := os.Getenv("BUBBLE_WA_SESSION"); p != "" {
		return p
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config", "bluebubble", "whatsapp", "session.db")
}

// openDevice opens the linked-device store. It holds the keys to the WhatsApp
// account, so it lives in a private directory with a private file.
func openDevice(ctx context.Context) (*store.Device, error) {
	path := sessionPath()
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, err
	}
	container, err := sqlstore.New(ctx, "sqlite3", "file:"+path+"?_foreign_keys=on&_busy_timeout=5000", waLog.Noop)
	if err != nil {
		return nil, err
	}
	os.Chmod(path, 0o600)
	return container.GetFirstDevice(ctx)
}

func fail(code int, format string, a ...any) {
	fmt.Fprintf(os.Stderr, format+"\n", a...)
	os.Exit(code)
}

func connected(ctx context.Context) *whatsmeow.Client {
	dev, err := openDevice(ctx)
	if err != nil {
		fail(exitFailed, "session store: %v", err)
	}
	if dev.ID == nil {
		fail(exitNotLinked, "not linked: run `bluebubble.py wa link` first")
	}
	cli := whatsmeow.NewClient(dev, waLog.Noop)
	if err := cli.Connect(); err != nil {
		fail(exitFailed, "connect: %v", err)
	}
	if !cli.WaitForConnection(30 * time.Second) {
		fail(exitFailed, "connect: timed out after 30s")
	}
	return cli
}

// writeQRImage saves a pairing QR code as a PNG big enough to scan from a
// screen. It's readable only by you: while valid it can link your account.
func writeQRImage(code, path string) error {
	c, err := qr.Encode(code, qr.L)
	if err != nil {
		return err
	}
	c.Scale = 8
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, c.PNG(), 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

func showImage(path string) {
	if runtime.GOOS == "darwin" {
		exec.Command("open", path).Run()
	}
}

func cmdLink(ctx context.Context, args []string) {
	fs := flag.NewFlagSet("link", flag.ExitOnError)
	phone := fs.String("phone", "", "pair with a code for this number instead of a QR code")
	qrImage := fs.String("qr-image", "", "also save each QR code to this PNG and open it")
	fs.Parse(args)
	dev, err := openDevice(ctx)
	if err != nil {
		fail(exitFailed, "session store: %v", err)
	}
	if dev.ID != nil {
		fmt.Printf("Already linked as %s. Run `bluebubble.py wa logout` first to link another account.\n", dev.ID.ToNonAD())
		return
	}
	store.SetOSInfo("BlueBubble", [3]uint32{1, 0, 0})
	cli := whatsmeow.NewClient(dev, waLog.Noop)
	qr, err := cli.GetQRChannel(ctx)
	if err != nil {
		fail(exitFailed, "pairing: %v", err)
	}
	if err := cli.Connect(); err != nil {
		fail(exitFailed, "connect: %v", err)
	}
	defer cli.Disconnect()
	asked := false
	for evt := range qr {
		switch {
		case evt.Event == "code" && *phone != "":
			if asked {
				continue
			}
			asked = true
			digits := regexp.MustCompile(`\D`).ReplaceAllString(*phone, "")
			code, err := cli.PairPhone(ctx, digits, true, whatsmeow.PairClientChrome, "Chrome (macOS)")
			if err != nil {
				fail(exitFailed, "pairing code: %v", err)
			}
			fmt.Printf("On your phone: WhatsApp > Settings > Linked devices > Link a device > Link with phone number instead.\nEnter this code: %s\n", code)
		case evt.Event == "code" && *qrImage != "":
			if err := writeQRImage(evt.Code, *qrImage); err != nil {
				fail(exitFailed, "QR image: %v", err)
			}
			showImage(*qrImage)
			fmt.Printf("QR code opened in Preview (%s). It changes every ~20s and reopens with the new one.\n"+
				"On your phone: WhatsApp > Settings > Linked devices > Link a device, then scan it.\n", *qrImage)
		case evt.Event == "code":
			fmt.Println("On your phone: WhatsApp > Settings > Linked devices > Link a device, then scan:")
			qrterminal.GenerateHalfBlock(evt.Code, qrterminal.L, os.Stdout)
		case evt == whatsmeow.QRChannelSuccess:
			if *qrImage != "" {
				os.Remove(*qrImage)
			}
			// Give the phone a moment to finish the handshake before we disconnect.
			time.Sleep(3 * time.Second)
			fmt.Printf("Linked as %s.\n", cli.Store.ID.ToNonAD())
			return
		case evt.Event == "error":
			fail(exitFailed, "pairing failed: %v", evt.Error)
		default:
			fail(exitFailed, "pairing ended: %s", evt.Event)
		}
	}
}

func cmdStatus(ctx context.Context) {
	dev, err := openDevice(ctx)
	if err != nil {
		fail(exitFailed, "session store: %v", err)
	}
	out := map[string]any{"linked": dev.ID != nil, "session": sessionPath()}
	if dev.ID != nil {
		out["jid"] = dev.ID.ToNonAD().String()
		out["name"] = dev.PushName
	}
	json.NewEncoder(os.Stdout).Encode(out)
	if dev.ID == nil {
		os.Exit(exitNotLinked)
	}
}

type multi []string

func (m *multi) String() string     { return strings.Join(*m, ",") }
func (m *multi) Set(v string) error { *m = append(*m, v); return nil }

func cmdSend(ctx context.Context, args []string) {
	fs := flag.NewFlagSet("send", flag.ExitOnError)
	to := fs.String("to", "", "chat ID (…@g.us, …@lid, …@s.whatsapp.net) or phone number")
	text := fs.String("text", "", "message text (with files: the first file's caption)")
	var files multi
	fs.Var(&files, "file", "file to send (repeatable)")
	fs.Parse(args)
	jid, err := parseTarget(*to)
	if err != nil {
		fail(exitUsage, "--to: %v", err)
	}
	items := plan(*text, files)
	if len(items) == 0 {
		fail(exitUsage, "nothing to send")
	}
	cli := connected(ctx)
	defer cli.Disconnect()
	if !deliver(ctx, cli, jid, items, os.Stdout) {
		os.Exit(exitFailed)
	}
}

func cmdLogout(ctx context.Context) {
	cli := connected(ctx)
	if err := cli.Logout(ctx); err != nil {
		fail(exitFailed, "logout: %v", err)
	}
	fmt.Println("Unlinked.")
}

func main() {
	if len(os.Args) < 2 {
		fail(exitUsage, "usage: wa-bridge link|status|send|logout")
	}
	ctx := context.Background()
	switch os.Args[1] {
	case "link":
		cmdLink(ctx, os.Args[2:])
	case "status":
		cmdStatus(ctx)
	case "send":
		cmdSend(ctx, os.Args[2:])
	case "logout":
		cmdLogout(ctx)
	default:
		fail(exitUsage, "unknown command %q", os.Args[1])
	}
}
