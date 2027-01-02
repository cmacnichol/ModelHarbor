// What Discover says of a model before a download: the engine it is made for, and for a model for
// sound whether it needs a codec or is one itself (docs/model-browser.md, "Engine and codec
// labels"; issue 476). Pure, so it is unit-tested (`npm test`).

// The service's fields on a search result and on a variant; absent from an older service.
export interface SoundFacts {
  engines?: string[];
  part?: "codec" | "voice" | null;
  needs?: "codec" | "more" | null;
}

export interface Label {
  text: string;
  hint: string;
  tone: "" | "warn" | "cap"; // the badge's class
}

const ENGINE: Record<string, string> = {
  crispasr: "CrispASR",
  "llama-cpp": "llama.cpp",
  omlx: "oMLX",
  "mlx-serve": "mlx-serve",
  basalt: "Basalt",
  splash: "Splash",
  "lm-studio": "LM Studio",
};

const PART: Record<"codec" | "voice", Label> = {
  codec: {
    text: "codec, not a model",
    tone: "warn",
    hint: "These files turn the output of a speech model into sound, or are another part of one. They do not speak on their own.",
  },
  voice: {
    text: "voice file, not a model",
    tone: "warn",
    hint: "A ready-made voice for a speech model. It does not speak on its own.",
  },
};

const NEEDS: Record<"codec" | "more", Label> = {
  codec: {
    text: "needs a codec",
    tone: "",
    hint: "This kind of speech model is served with a codec from another repository. Download brings the codec too and links it; for a model that is already in the Library, use Get codec there.",
  },
  more: {
    text: "may need more files",
    tone: "",
    hint: "ModelHarbor does not know whether this kind of speech model is complete as one file. It may need a codec or a voice file: see the model card.",
  },
};

export const engineNames = (engines: string[]): string => engines.map((e) => ENGINE[e] ?? e).join(" or ");

export function soundLabels(f: SoundFacts): Label[] {
  if (f.part) return [PART[f.part]];
  const out: Label[] = [];
  if (f.engines?.length) {
    const names = engineNames(f.engines);
    out.push({
      text: `for ${names}`,
      tone: "cap",
      hint: `Made for ${names}, by what the repository and its files say. It was not tried.`,
    });
  }
  if (f.needs) out.push(NEEDS[f.needs]);
  return out;
}

// What the model page says above Download about the chosen variant, when the user should know it
// first; the engine alone is no reason for a sentence.
export function soundNotices(f: SoundFacts): { text: string; warn: boolean }[] {
  return soundLabels(f)
    .filter((l) => l.tone !== "cap")
    .map((l) => ({ text: `${l.text[0].toUpperCase()}${l.text.slice(1)}. ${l.hint}`, warn: l.tone === "warn" }));
}
