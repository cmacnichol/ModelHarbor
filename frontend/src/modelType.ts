// The model type: what a model produces, as the service read it from the source
// (backend sources/model_type.py; docs/model-browser.md, "Model type").
export type ModelType =
  | "text"
  | "embedding"
  | "reranker"
  | "image"
  | "video"
  | "speech"
  | "transcription"
  | "audio"
  | "other"
  | "unknown";

const LABEL: Record<ModelType, string> = {
  text: "Text",
  embedding: "Embedding",
  reranker: "Reranker",
  image: "Image",
  video: "Video",
  speech: "Speech",
  transcription: "Transcription",
  audio: "Audio",
  other: "Other",
  unknown: "Unknown type",
};

export const MODEL_TYPES = Object.keys(LABEL) as ModelType[]; // in the order lists show them
export const isModelType = (type: string): type is ModelType => (MODEL_TYPES as string[]).includes(type);

// What a Discover search can ask for: "any", or a type the source has tasks for.
export type TypeFilter = "any" | Exclude<ModelType, "other" | "unknown">;
export const TYPE_FILTERS: { value: TypeFilter; label: string }[] = [
  { value: "any", label: "Any type" },
  ...(["text", "embedding", "reranker", "image", "video", "speech", "transcription", "audio"] as const).map((value) => ({
    value,
    label: LABEL[value],
  })),
];

export const MODEL_TYPE_HINT = "Model type: what the model produces, by the task the source gives";

// The badge text; a type the service did not send, or one this page does not know, is unknown.
export function modelTypeLabel(type: ModelType | null | undefined): string {
  return (type && LABEL[type]) || LABEL.unknown;
}

// The same for a list, where an unknown type shows no badge.
export function knownTypeLabel(type: ModelType | null | undefined): string | null {
  const label = modelTypeLabel(type);
  return label === LABEL.unknown ? null : label;
}
