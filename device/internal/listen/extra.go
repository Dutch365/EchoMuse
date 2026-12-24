package listen

// ExtraWake is what a crossing may do, by which classifier it came from: the
// primary, or one of owwExtraModels (HV-63).
//
// wake: every wake word is a wake, over a reply too (HV-389). The reply is cut
// on the device at the crossing whichever word it was (CutReplyOnBarge, which
// reads wake and never ring), and the controller checks a personal phrase's
// speaker before it starts a turn. replyInWindow (VoiceAudible(ScoreSpan))
// used to turn an extra's crossing into a report; it stays an argument so the
// rule for a wake over a reply is stated, and tested, here.
//
// ring says whether the device lights the listening ring (and ducks music) at
// the crossing (#263). A personal phrase does not: its check takes up to 1.5s
// and may reject, and what to show meanwhile is the controller's to decide.
func ExtraWake(primary, personal, replyInWindow bool) (wake, ring bool) {
	return true, primary || !personal
}
