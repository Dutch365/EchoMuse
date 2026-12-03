package config

import (
	"encoding/json"
	"testing"
)

// HV-63: a device that was never sent owwExtraModels scores one classifier,
// exactly as before.
func TestNoExtraWakeModelsByDefault(t *testing.T) {
	d := &Device{}
	d.loadDefaults()
	if got := d.Snapshot().OwwExtraModels; got == nil || len(*got) != 0 {
		t.Fatalf("default extras = %v, want an empty list", got)
	}
}

func TestExtraWakeModelsArriveAndClear(t *testing.T) {
	d := &Device{}
	d.loadDefaults()

	var msg ConfigMessage
	body := `{"type":"config","owwExtraModels":[
		{"model":"hey_princess_mermaid","threshold":0.65,"personal":true},
		{"model":"/app/data/oww_models/hey_grok.onnx","threshold":0.7,"personal":true}]}`
	if err := json.Unmarshal([]byte(body), &msg); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	d.Apply(msg)
	got := *d.Snapshot().OwwExtraModels
	if len(got) != 2 || got[0].Model != "hey_princess_mermaid" || got[0].Threshold != 0.65 ||
		!got[0].Personal || got[1].Model != "/app/data/oww_models/hey_grok.onnx" {
		t.Fatalf("extras = %+v", got)
	}

	// A sparse push (no key) leaves them alone.
	d.Apply(ConfigMessage{Type: "config", OwwThreshold: 0.6})
	if n := len(*d.Snapshot().OwwExtraModels); n != 2 {
		t.Fatalf("a push without the key changed the extras to %d", n)
	}

	// An EMPTY list is a value, and it must reach the device: removing the
	// last personal phrase has to stop the device scoring it.
	msg = ConfigMessage{}
	if err := json.Unmarshal([]byte(`{"type":"config","owwExtraModels":[]}`), &msg); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if msg.OwwExtraModels == nil {
		t.Fatal("an empty list unmarshalled as absent")
	}
	d.Apply(msg)
	if n := len(*d.Snapshot().OwwExtraModels); n != 0 {
		t.Fatalf("an empty list left %d extras", n)
	}
}

// The snapshot is a copy: a caller holding it cannot see a later push, or
// write into the live config.
func TestExtraWakeModelsSnapshotIsACopy(t *testing.T) {
	d := &Device{}
	d.loadDefaults()
	list := []ExtraWakeModel{{Model: "a", Threshold: 0.5, Personal: true}}
	d.Apply(ConfigMessage{OwwExtraModels: &list})
	snap := d.Snapshot().OwwExtraModels
	(*snap)[0].Model = "changed"
	list[0].Model = "changed too"
	if got := (*d.Snapshot().OwwExtraModels)[0].Model; got != "a" {
		t.Fatalf("live config aliased: %q", got)
	}
}
