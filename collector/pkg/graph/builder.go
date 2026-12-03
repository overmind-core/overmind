package graph

import (
	"sync"
	"time"

	"github.com/overmind/tracing/tracetypes"
)

const DefaultSpanLimit = 50_000

const msPerDay int64 = 24 * 60 * 60 * 1000

type GraphBuilder struct {
	source     tracetypes.SpanSource
	store      *GraphStore
	windowDays uint32
	spanLimit  int
}

func NewGraphBuilder(source tracetypes.SpanSource, store *GraphStore, windowDays uint32) *GraphBuilder {
	if windowDays < 1 {
		windowDays = 1
	}
	return &GraphBuilder{source: source, store: store, windowDays: windowDays, spanLimit: DefaultSpanLimit}
}

func (b *GraphBuilder) WithSpanLimit(limit int) *GraphBuilder {
	if limit < 1 {
		limit = 1
	}
	b.spanLimit = limit
	return b
}

func (b *GraphBuilder) Store() *GraphStore { return b.store }

func (b *GraphBuilder) AmendOnce() (AmendReport, error) {
	since := time.Now().UnixMilli() - int64(b.windowDays)*msPerDay
	spans, err := b.source.RecentSpans(since, b.spanLimit)
	if err != nil {
		return AmendReport{}, err
	}
	return b.store.AmendSpans(spans)
}

func SpawnWorker(builder *GraphBuilder, interval time.Duration) *Worker {
	return SpawnWorkerWithDelay(builder, 0, interval)
}

type Worker struct {
	stop chan struct{}
	done chan struct{}
}

func (w *Worker) Abort() {
	select {
	case <-w.stop:
	default:
		close(w.stop)
	}
	<-w.done
}

func SpawnWorkerWithDelay(builder *GraphBuilder, initialDelay, interval time.Duration) *Worker {
	w := &Worker{stop: make(chan struct{}), done: make(chan struct{})}
	go func() {
		defer close(w.done)
		if initialDelay > 0 {
			timer := time.NewTimer(initialDelay)
			select {
			case <-w.stop:
				timer.Stop()
				return
			case <-timer.C:
			}
		}
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			builder.AmendOnce()
			select {
			case <-w.stop:
				return
			case <-ticker.C:
			}
		}
	}()
	return w
}

// Keep the builder usable from multiple goroutines.
var _ = sync.Mutex{}
