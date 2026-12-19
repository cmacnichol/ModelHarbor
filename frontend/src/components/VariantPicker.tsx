// The variant picker: one row per variant of a model page's repositories, with size and fit.
// Used by the model page's download options and by the found model's Set match editor
// (docs/model-browser.md, "Model detail page"; docs/tiering.md, "Importing models already on
// a tier").
import { useState, type ReactNode } from "react";
import { gb, type Variant } from "../api";
import { dependencyBadge } from "../variantBadge";
import { variantSource } from "../variantSource";

const COMMON = new Set(["Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0"]);

export interface VariantPickerProps {
  variants: Variant[];
  chosen: string | null; // a variant id
  onChoose: (id: string) => void;
  label: string; // the radio group's accessible name
  // The family the page combines: each row then says which of its repositories it is from.
  family?: string;
  bestFit?: string | null; // a variant id, marked "best fit" when there is more than one variant
  // Extra badges for one row, after the best-fit badge.
  tags?: (v: Variant) => ReactNode;
  // Rows that stay visible while a long list is folded, besides the usual quantizations,
  // the best fit and the selection.
  keep?: (v: Variant) => boolean;
}

export default function VariantPicker({ variants, chosen, onChoose, label, family, bestFit, tags, keep }: VariantPickerProps) {
  const [showAll, setShowAll] = useState(false);
  // Long quantization lists start folded to the usual choices, the best fit, the selection
  // and whatever the caller keeps.
  const foldable = variants.length > 8;
  const visible =
    foldable && !showAll
      ? variants.filter(
          (v) =>
            (COMMON.has(v.key) && v.fit !== "too-large") ||
            v.id === bestFit ||
            v.id === chosen ||
            (keep?.(v) ?? false),
        )
      : variants;
  return (
    <>
      <div className="options" role="radiogroup" aria-label={label}>
        {visible.map((v) => {
          const source = variantSource(v, family ?? "", variants);
          return (
          <button
            key={v.id}
            role="radio"
            aria-checked={chosen === v.id}
            className={`option ${chosen === v.id ? "selected" : ""}`}
            onClick={() => onChoose(v.id)}
          >
            <span className="mono option-name">{v.quantization ?? v.key}</span>
            <span className="option-tags">
              {source && <span className="mono muted small" title={`From ${v.repo}`}>{source}</span>}
              {bestFit === v.id && variants.length > 1 && (
                <span className="badge lib" title="The largest option that fits the memory budget">best fit</span>
              )}
              {tags?.(v)}
              {v.dependencies.length > 0 && (
                <span className="badge" title={v.dependencies.map((d) => d.path).join(", ")}>{dependencyBadge(v)}</span>
              )}
            </span>
            <span className={`fit fit-${v.fit}`}>{v.fit.replace("-", " ")}</span>
            <span className="num option-size">{gb(v.total_bytes)}</span>
          </button>
          );
        })}
      </div>
      {foldable && (
        <button className="link" onClick={() => setShowAll(!showAll)}>
          {showAll ? "Show fewer options" : `Show all ${variants.length} options`}
        </button>
      )}
    </>
  );
}
