// The variant picker: one row per variant of a model page's repositories, with size and fit.
// Used by the model page's download options and by the found model's Set match editor
// (docs/model-browser.md, "Model detail page"; docs/tiering.md, "Importing models already on
// a tier").
import { useEffect, useId, useState, type ReactNode } from "react";
import { gb, type Variant } from "../api";
import { inMemory, MEMORY_TITLE } from "../memorySize";
import SoundBadges from "./SoundBadges";
import { dependencyBadge } from "../variantBadge";
import { variantSource } from "../variantSource";

const COMMON = new Set(["Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0"]);

export interface VariantPickerProps {
  variants: Variant[];
  groupByFormat?: boolean;
  revealRequest?: number; // also reveal a repeated suggestion of the current selection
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

export default function VariantPicker(props: VariantPickerProps) {
  const { variants, groupByFormat, label, chosen, bestFit } = props;
  const groups = new Map<string, Variant[]>();
  if (groupByFormat) {
    for (const v of variants) {
      if (!groups.has(v.format)) groups.set(v.format, []);
      groups.get(v.format)!.push(v);
    }
  }
  const fallback = !variants.some((v) => v.id === chosen || v.id === bestFit);
  return (
    <div className="options" role="radiogroup" aria-label={label}>
      {groups.size < 2 ? (
        <OptionList {...props} rows={variants} />
      ) : (
        Array.from(groups, ([format, rows], i) => (
          <FormatSection
            key={format}
            {...props}
            format={format}
            rows={rows.sort((a, b) => a.total_bytes - b.total_bytes)}
            initiallyOpen={fallback && i === 0}
          />
        ))
      )}
    </div>
  );
}

type ListProps = VariantPickerProps & { rows: Variant[] };

function FormatSection({ format, initiallyOpen, ...props }: ListProps & { format: string; initiallyOpen: boolean }) {
  const { rows, chosen, bestFit, revealRequest } = props;
  const id = useId();
  const selected = rows.find((v) => v.id === chosen);
  const best = rows.some((v) => v.id === bestFit);
  const [open, setOpen] = useState(initiallyOpen || !!selected || best);
  // By id: a split build is a new object whenever its table or the Library is read again,
  // and that must not reopen a section the user collapsed.
  const selectedId = selected?.id;
  useEffect(() => {
    if (selectedId) setOpen(true);
  }, [selectedId, revealRequest]);

  return (
    <div className="format-section">
      <button type="button" className="format-toggle" aria-expanded={open} aria-controls={id}
              onClick={() => setOpen(!open)}>
        <span aria-hidden="true">{open ? "▾" : "▸"}</span>
        <strong>{format.toUpperCase()}</strong>
        <span className="muted">({rows.length})</span>
        {!open && selected && <span className="badge">Selected · {selected.quantization ?? selected.key}</span>}
        {!open && best && <span className="badge lib">best fit</span>}
      </button>
      <div id={id} hidden={!open}>
        <OptionList {...props} />
      </div>
    </div>
  );
}

function OptionList({ rows, variants, chosen, onChoose, family, bestFit, tags, keep }: ListProps) {
  const [showAll, setShowAll] = useState(false);
  // Long quantization lists start folded to the usual choices, the best fit, the selection
  // and whatever the caller keeps.
  const foldable = rows.length > 8;
  const filtered =
    foldable && !showAll
      ? rows.filter(
          (v) =>
            (COMMON.has(v.key) && v.fit !== "too-large") ||
            v.id === bestFit ||
            v.id === chosen ||
            (keep?.(v) ?? false),
        )
      : rows;
  // A format with no usual choices still needs a row when expanded.
  const visible = rows !== variants && !filtered.length ? rows.slice(0, 1) : filtered;
  return (
    <>
      <div className="options">
        {visible.map((v) => {
          const source = variantSource(v, family ?? "", variants);
          const memory = inMemory(v);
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
              <SoundBadges facts={v} />
              {v.dependencies.length > 0 && (
                <span className="badge" title={v.dependencies.map((d) => d.path).join(", ")}>{dependencyBadge(v)}</span>
              )}
              {memory !== null && (
                <span className="muted small" title={MEMORY_TITLE}>{gb(memory)} in memory</span>
              )}
            </span>
            {/* Without a verdict the cell stays, so the sizes keep their column. */}
            {v.fit ? <span className={`fit fit-${v.fit}`}>{v.fit.replace("-", " ")}</span> : <span />}
            <span className="num option-size">{gb(v.total_bytes)}</span>
          </button>
          );
        })}
      </div>
      {foldable && (
        <button className="link" onClick={() => setShowAll(!showAll)}>
          {showAll ? "Show fewer options" : `Show all ${rows.length} options`}
        </button>
      )}
    </>
  );
}
