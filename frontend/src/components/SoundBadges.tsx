// The engine and codec labels of a search result or a variant (soundLabels.ts).
import { soundLabels, type SoundFacts } from "../soundLabels";

export default function SoundBadges({ facts }: { facts: SoundFacts }) {
  return soundLabels(facts).map((l) => (
    <span key={l.text} className={`badge ${l.tone}`.trim()} title={l.hint}>{l.text}</span>
  ));
}
