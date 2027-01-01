// Which of a model's codec and voice file the Library shows.
import type { Artifact, SpeechFile } from "./api";

// A speech model is not always known as one (some are tagged as text models), so a file in the
// library that is named as a codec or voice also brings the choice.
export function shownSpeechFiles(model: Pick<Artifact, "model_type">, files: SpeechFile[]): SpeechFile[] {
  const sounds = model.model_type === "speech" || model.model_type === "audio";
  return files.filter((f) => f.linked !== null
    || (f.candidates.length > 0 && (sounds || f.candidates.some((c) => c.named))));
}
