package ort

/*
#include "shim.h"
*/
import "C"

import (
	"fmt"

	"github.com/wilbowes/EchoMuse/internal/wakeword"
)

// ClassifierSession is one wake word head loaded on its own, without the
// feature models (HV-63). It reads the same [1, 16, 96] embedding window as
// the Inferer's own classifier, so the device scores any number of phrases on
// ONE mel+embedding stream: wakeword.Detector.ScoreWith hands every session
// the window the primary just scored.
//
// Not safe for concurrent use, for the Inferer's reason: it is driven from the
// scorer goroutine alone.
type ClassifierSession struct {
	md   *model
	name string
}

// NewClassifier loads one classifier with the runtime's options. A file that
// is missing, or not a classifier ORT can load, is an error for the caller to
// log and skip: an extra phrase must never cost the primary its wake word.
func (r *Runtime) NewClassifier(path string, o Options) (*ClassifierSession, error) {
	if o.Threads < 1 {
		return nil, fmt.Errorf("ort: Threads must be at least 1, got %d", o.Threads)
	}
	md, err := r.load(path, "classifier", o)
	if err != nil {
		return nil, err
	}
	return &ClassifierSession{md: md, name: path}, nil
}

// Classify runs the head over the 16x96 feature window and returns the score.
func (c *ClassifierSession) Classify(feats []float32) (float32, error) {
	if c.md == nil {
		return 0, ErrClosed
	}
	if want := wakeword.FeatWindow * wakeword.FeatDim; len(feats) != want {
		return 0, fmt.Errorf("ort: classify wants %d values, got %d", want, len(feats))
	}
	shape := [3]C.int64_t{1, wakeword.FeatWindow, wakeword.FeatDim}
	out, err := runModel(c.md, feats, shape[:])
	if err != nil {
		return 0, err
	}
	// The first output, one score per frame: em_oww_check requires a
	// [1, 1] head, and a model that slipped past it is refused here rather
	// than scored on whatever its first value means.
	if len(out) != 1 {
		return 0, fmt.Errorf("ort: classify produced %d values, want 1", len(out))
	}
	return out[0], nil
}

// Close releases the session. Safe to call twice.
func (c *ClassifierSession) Close() error {
	if c.md != nil {
		C.em_model_free(&c.md.m)
		c.md = nil
	}
	return nil
}

var _ wakeword.Classifier = (*ClassifierSession)(nil)
