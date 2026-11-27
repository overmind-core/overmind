package otel

import (
	"bytes"
	"compress/gzip"
	"fmt"
	"io"
	"strings"
)

const (
	MaxBodyBytes         = 32 * 1024 * 1024
	MaxDecompressedBytes = 64 * 1024 * 1024
	MaxPageSize          = 500
)

var IngestPaths = []string{
	"/api/v1/traces",
	"/v1/traces",
	"/api/v1/metrics",
	"/v1/metrics",
	"/api/v1/logs",
	"/v1/logs",
}

const (
	IngestProtoType  = "application/x-protobuf"
	ConnectProtoType = "application/proto"
	JSONType         = "application/json"
)

type Format int

const (
	FormatProto Format = iota
	FormatJSON
)

func FormatFromContentType(contentType string, protoTypes []string) (Format, bool) {
	media := contentType
	if i := strings.IndexByte(media, ';'); i >= 0 {
		media = media[:i]
	}
	media = strings.ToLower(strings.TrimSpace(media))
	if media == JSONType {
		return FormatJSON, true
	}
	for _, proto := range protoTypes {
		if media == proto {
			return FormatProto, true
		}
	}
	return 0, false
}

func (f Format) ContentType(protoType string) string {
	if f == FormatJSON {
		return JSONType
	}
	return protoType
}

func Decompress(contentEncoding string, body []byte) ([]byte, error) {
	encoding := strings.ToLower(strings.TrimSpace(contentEncoding))
	if encoding == "" {
		encoding = "identity"
	}
	switch encoding {
	case "identity":
		return body, nil
	case "gzip":
		r, err := gzip.NewReader(bytes.NewReader(body))
		if err != nil {
			return nil, fmt.Errorf("invalid gzip body: %s", err)
		}
		defer r.Close()
		out, err := io.ReadAll(io.LimitReader(r, MaxDecompressedBytes))
		if err != nil {
			return nil, fmt.Errorf("invalid gzip body: %s", err)
		}
		return out, nil
	default:
		return nil, fmt.Errorf("unsupported encoding %s", encoding)
	}
}
