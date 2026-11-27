package otel

import (
	"bytes"
	"compress/gzip"
	"strings"
	"testing"
)

func TestFormatFromContentType(t *testing.T) {
	f, ok := FormatFromContentType("application/json; charset=utf-8", []string{IngestProtoType})
	if !ok || f != FormatJSON {
		t.Fatal(f, ok)
	}
	f, ok = FormatFromContentType("Application/X-Protobuf", []string{IngestProtoType})
	if !ok || f != FormatProto || f.ContentType(IngestProtoType) != IngestProtoType {
		t.Fatal(f, ok)
	}
	if _, ok := FormatFromContentType("text/plain", []string{IngestProtoType}); ok {
		t.Fatal("accepted plain")
	}
	if _, ok := FormatFromContentType("application/x-protobuf", []string{ConnectProtoType}); ok {
		t.Fatal("ingest proto accepted on connect")
	}
}

func TestDecompressGzip(t *testing.T) {
	var buf bytes.Buffer
	w := gzip.NewWriter(&buf)
	if _, err := w.Write([]byte("spans")); err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	out, err := Decompress("gzip", buf.Bytes())
	if err != nil || string(out) != "spans" {
		t.Fatal(out, err)
	}
	plain, err := Decompress("", []byte("raw"))
	if err != nil || string(plain) != "raw" {
		t.Fatal(plain, err)
	}
	if _, err := Decompress("br", []byte("x")); err == nil || !strings.Contains(err.Error(), "unsupported encoding br") {
		t.Fatal(err)
	}
	if _, err := Decompress("gzip", []byte("not-gzip")); err == nil || !strings.Contains(err.Error(), "invalid gzip body") {
		t.Fatal(err)
	}
}
