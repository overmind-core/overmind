package main

import (
	"log"
	"net/http"
	"os"
	"time"

	"github.com/overmind/tracing/server"
)

func main() {
	app := server.New()
	if dir := os.Getenv("STATIC_DIR"); dir != "" {
		app.StaticDir = dir
	}
	addr := os.Getenv("OTEL_LISTEN_ADDR")
	if addr == "" {
		addr = "0.0.0.0:8080"
	}
	go server.RunEvalWorker(app.Store)
	log.Printf("go otel server listening on %s", addr)
	srv := &http.Server{Addr: addr, Handler: app.Handler(), ReadHeaderTimeout: 10 * time.Second}
	if err := srv.ListenAndServe(); err != nil {
		log.Fatal(err)
	}
}
