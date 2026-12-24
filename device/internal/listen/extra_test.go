package listen

import "testing"

func TestExtraWake(t *testing.T) {
	cases := []struct {
		name                     string
		primary, personal, reply bool
		wake, ring               bool
	}{
		{"primary", true, false, false, true, true},
		{"primary over a reply is a barge, as before", true, false, true, true, true},
		{"personal: a wake, no ring until the ack", false, true, false, true, false},
		{"personal over a reply: a barge, still no ring until the ack", false, true, true, true, false},
		{"non-personal extra: a wake with the ring", false, false, false, true, true},
		{"non-personal extra over a reply: a barge with the ring", false, false, true, true, true},
	}
	for _, c := range cases {
		wake, ring := ExtraWake(c.primary, c.personal, c.reply)
		if wake != c.wake || ring != c.ring {
			t.Errorf("%s: got wake=%v ring=%v, want wake=%v ring=%v", c.name, wake, ring, c.wake, c.ring)
		}
	}
}

// Every wake word cuts the reply at its crossing (HV-389). A personal phrase's
// ring is held back for the speaker check; its cut must not be.
func TestEveryWakeWordCutsTheReplyRingOrNot(t *testing.T) {
	on := true
	for _, c := range []struct {
		name              string
		primary, personal bool
	}{{"primary", true, false}, {"extra", false, false}, {"personal", false, true}} {
		f := &countingFlusher{}
		wake, _ := ExtraWake(c.primary, c.personal, true)
		if !CutReplyOnBarge(f, wake, &on) || f.n != 1 {
			t.Errorf("%s: over a reply flushed %d times, want 1", c.name, f.n)
		}
	}
}
