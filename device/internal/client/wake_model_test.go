package client

import (
	"testing"
	"time"
)

// HV-63: oww_wake names the classifier that won, so the controller can tell
// which phrase fired. An absent model (old firmware) means the primary.
func TestOwwWakeCarriesTheWinningModel(t *testing.T) {
	at := time.Unix(1_700_000_000, 0)
	msg := owwWakeMessage(0.9, 0.65, at, 7, 0.01, false, nil, nil, "hey_princess_mermaid")
	if msg["model"] != "hey_princess_mermaid" {
		t.Fatalf("model = %v", msg["model"])
	}
	if _, ok := owwWakeMessage(0.9, 0.5, at, 7, 0.01, false, nil, nil, "")["model"]; ok {
		t.Fatal("an unknown model must be omitted, never sent empty")
	}
}

// A primary shadow crossing is the message older firmware sends; only an
// extra's names its model.
func TestShadowCrossNamesOnlyAnExtra(t *testing.T) {
	plain := owwShadowCrossMessage(0.6, 40, "")
	if len(plain) != 3 || plain["type"] != "oww_shadow_cross" {
		t.Fatalf("primary shadow cross changed: %v", plain)
	}
	if got := owwShadowCrossMessage(0.7, 40, "hey_wing_nut")["model"]; got != "hey_wing_nut" {
		t.Fatalf("extra's model = %v", got)
	}
}
