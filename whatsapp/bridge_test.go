package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"image/png"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
)

func TestParseTarget(t *testing.T) {
	ok := map[string]string{
		"120363425366197976@g.us":    "120363425366197976@g.us",
		"160847229902928@lid":        "160847229902928@lid",
		"15551234567@s.whatsapp.net": "15551234567@s.whatsapp.net",
		"+1 (555) 123-4567":          "15551234567@s.whatsapp.net",
		"447723442078":               "447723442078@s.whatsapp.net",
	}
	for in, want := range ok {
		got, err := parseTarget(in)
		if err != nil || got.String() != want {
			t.Errorf("parseTarget(%q) = %v, %v; want %s", in, got, err, want)
		}
	}
	// Status updates, broadcast lists, WhatsApp's own account and junk are never targets.
	for _, in := range []string{"", "status@broadcast", "123@broadcast", "0@s.whatsapp.net", "hello", "12@example.com", "+1 555"} {
		if got, err := parseTarget(in); err == nil {
			t.Errorf("parseTarget(%q) = %v; want an error", in, got)
		}
	}
}

func TestClassify(t *testing.T) {
	mp4 := append([]byte{0, 0, 0, 0x18}, []byte("ftypmp42")...)
	png := []byte("\x89PNG\r\n\x1a\n")
	jpg := []byte("\xff\xd8\xff\xe0")
	cases := []struct {
		name string
		head []byte
		kind mediaKind
		mime string
	}{
		{"clip.mp4", mp4, kindVideo, "video/mp4"},
		{"photo.png", png, kindImage, "image/png"},
		{"photo.JPG", jpg, kindImage, "image/jpeg"},
		{"song.mp3", []byte("ID3\x03"), kindAudio, "audio/mpeg"},
		{"memo.m4a", nil, kindAudio, "audio/mp4"},
		// WhatsApp only plays MP4 inline; a QuickTime file goes as a document so it still arrives intact.
		{"IMG_1.MOV", nil, kindDocument, "video/quicktime"},
		{"brief.pdf", []byte("%PDF-1.7"), kindDocument, "application/pdf"},
		{"notes", []byte("plain words"), kindDocument, "text/plain; charset=utf-8"},
	}
	for _, c := range cases {
		kind, mime := classify(c.name, c.head)
		if kind != c.kind || mime != c.mime {
			t.Errorf("classify(%q) = %v %q; want %v %q", c.name, kind, mime, c.kind, c.mime)
		}
	}
}

func TestPlanPutsTextOnFirstFileAsCaption(t *testing.T) {
	got := plan("Cleo Pay!", []string{"/a/v.mp4", "/a/b.pdf"})
	want := []item{{Path: "/a/v.mp4", Caption: "Cleo Pay!"}, {Path: "/a/b.pdf"}}
	if len(got) != 2 || got[0] != want[0] || got[1] != want[1] {
		t.Fatalf("plan = %+v; want %+v", got, want)
	}
	if got := plan("hi", nil); len(got) != 1 || got[0] != (item{Text: "hi"}) {
		t.Fatalf("text only plan = %+v", got)
	}
	if got := plan("", nil); len(got) != 0 {
		t.Fatalf("empty plan = %+v", got)
	}
}

func TestBuildMediaMessage(t *testing.T) {
	up := whatsmeow.UploadResponse{URL: "u", DirectPath: "/d", MediaKey: []byte{1}, FileEncSHA256: []byte{2}, FileSHA256: []byte{3}, FileLength: 9}
	v := buildMediaMessage(kindVideo, "video/mp4", "v.mp4", "Cleo Pay!", up).GetVideoMessage()
	if v == nil || v.GetCaption() != "Cleo Pay!" || v.GetMimetype() != "video/mp4" || v.GetDirectPath() != "/d" || v.GetFileLength() != 9 {
		t.Fatalf("video message = %+v", v)
	}
	d := buildMediaMessage(kindDocument, "application/pdf", "brief.pdf", "", up).GetDocumentMessage()
	if d == nil || d.GetFileName() != "brief.pdf" || d.GetTitle() != "brief.pdf" || d.Caption != nil {
		t.Fatalf("document message = %+v", d)
	}
	a := buildMediaMessage(kindAudio, "audio/mpeg", "s.mp3", "ignored", up).GetAudioMessage()
	if a == nil || a.GetPTT() {
		t.Fatalf("audio message = %+v", a)
	}
	if i := buildMediaMessage(kindImage, "image/png", "p.png", "c", up).GetImageMessage(); i == nil || i.GetCaption() != "c" {
		t.Fatalf("image message = %+v", i)
	}
}

type fakeSender struct {
	sent    []*waE2E.Message
	failAt  int // 1-based send number that fails; 0 = never
	uploads []whatsmeow.MediaType
}

func (f *fakeSender) Upload(_ context.Context, data []byte, mt whatsmeow.MediaType) (whatsmeow.UploadResponse, error) {
	f.uploads = append(f.uploads, mt)
	return whatsmeow.UploadResponse{DirectPath: "/x", FileLength: uint64(len(data))}, nil
}

func (f *fakeSender) SendMessage(_ context.Context, _ types.JID, m *waE2E.Message, _ ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error) {
	f.sent = append(f.sent, m)
	if f.failAt == len(f.sent) {
		return whatsmeow.SendResponse{}, errors.New("server said no")
	}
	return whatsmeow.SendResponse{ID: "MSG" + string(rune('0'+len(f.sent))), Timestamp: time.Unix(1797300000, 0)}, nil
}

func lines(t *testing.T, b *bytes.Buffer) []result {
	t.Helper()
	var out []result
	for _, l := range strings.Split(strings.TrimSpace(b.String()), "\n") {
		var r result
		if err := json.Unmarshal([]byte(l), &r); err != nil {
			t.Fatalf("bad JSON line %q: %v", l, err)
		}
		out = append(out, r)
	}
	return out
}

func TestDeliverReportsEachItem(t *testing.T) {
	dir := t.TempDir()
	vid := filepath.Join(dir, "v.mp4")
	os.WriteFile(vid, append([]byte{0, 0, 0, 0x18}, []byte("ftypmp42....")...), 0o600)
	f := &fakeSender{}
	var buf bytes.Buffer
	jid, _ := parseTarget("120363425366197976@g.us")
	if !deliver(context.Background(), f, jid, plan("Cleo Pay!", []string{vid}), &buf) {
		t.Fatal("deliver reported failure")
	}
	rs := lines(t, &buf)
	if len(rs) != 1 || rs[0].Status != "sent" || rs[0].Item != "v.mp4" || rs[0].ID != "MSG1" || rs[0].Timestamp == "" {
		t.Fatalf("results = %+v", rs)
	}
	if len(f.uploads) != 1 || f.uploads[0] != whatsmeow.MediaVideo || f.sent[0].GetVideoMessage().GetCaption() != "Cleo Pay!" {
		t.Fatalf("uploads=%v sent=%v", f.uploads, f.sent)
	}
}

func TestDeliverStopsAtFirstFailure(t *testing.T) {
	dir := t.TempDir()
	a, b := filepath.Join(dir, "a.pdf"), filepath.Join(dir, "b.pdf")
	os.WriteFile(a, []byte("%PDF-1.7"), 0o600)
	os.WriteFile(b, []byte("%PDF-1.7"), 0o600)
	f := &fakeSender{failAt: 2}
	var buf bytes.Buffer
	jid, _ := parseTarget("+15551234567")
	if deliver(context.Background(), f, jid, plan("", []string{a, b, a}), &buf) {
		t.Fatal("deliver reported success")
	}
	rs := lines(t, &buf)
	if len(rs) != 2 || rs[0].Status != "sent" || rs[1].Status != "failed" || !strings.Contains(rs[1].Error, "server said no") {
		t.Fatalf("results = %+v", rs)
	}
	if len(f.sent) != 2 {
		t.Fatalf("kept sending after a failure: %d sends", len(f.sent))
	}
}

func TestDeliverMissingFileFailsBeforeSending(t *testing.T) {
	f := &fakeSender{}
	var buf bytes.Buffer
	jid, _ := parseTarget("+15551234567")
	if deliver(context.Background(), f, jid, plan("", []string{"/nope/missing.mp4"}), &buf) {
		t.Fatal("deliver reported success")
	}
	if rs := lines(t, &buf); rs[0].Status != "failed" || len(f.sent) != 0 {
		t.Fatalf("results = %+v sent=%d", rs, len(f.sent))
	}
}

func TestWriteQRImage(t *testing.T) {
	path := filepath.Join(t.TempDir(), "qr", "link-qr.png")
	if err := writeQRImage("2@abc,def,ghi,jkl", path); err != nil {
		t.Fatal(err)
	}
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	img, err := png.Decode(f)
	if err != nil {
		t.Fatalf("not a PNG: %v", err)
	}
	b := img.Bounds()
	if b.Dx() != b.Dy() || b.Dx() < 200 {
		t.Fatalf("QR image is %dx%d; want a square of at least 200px", b.Dx(), b.Dy())
	}
	if st, _ := os.Stat(path); st.Mode().Perm() != 0o600 {
		t.Fatalf("QR image mode %v; want 0600", st.Mode().Perm())
	}
}
