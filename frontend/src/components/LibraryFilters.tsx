// The Library's structured filters (issue 142): format, quantization, the tiers holding a
// verified copy, storage policy, engine types, model type, tags, size and state flags, with a removable
// chip per choice. The rules live in ../libraryFilter.ts; this only draws them.
import { useState } from "react";
import type { Artifact, Tier } from "../api";
import {
  FLAGS, activeCount, chips, distinct, emptyFilters, followTag, hasTag, tagsInUse, toggleTag, typeName, typesInUse,
  type Filters, type Flag,
} from "../libraryFilter";
import { worksWith } from "../engineChoice";
import TagManager from "./TagManager";

function toggle<T>(list: T[], v: T): T[] {
  return list.includes(v) ? list.filter((x) => x !== v) : [...list, v];
}

function Group({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <fieldset className="filter-group">
      <legend className="small muted">{title}</legend>
      {children}
    </fieldset>
  );
}

function Checks<T extends string>({ values, chosen, onToggle, label }: {
  values: T[]; chosen: T[]; onToggle: (v: T) => void; label?: (v: T) => string;
}) {
  if (values.length === 0) return <span className="small muted">none in the library</span>;
  return (
    <>
      {values.map((v) => (
        <label key={v} className="check small">
          <input type="checkbox" checked={chosen.includes(v)} onChange={() => onToggle(v)} />
          {label ? label(v) : v}
        </label>
      ))}
    </>
  );
}

const gbValue = (n: number | null) => (n === null ? "" : String(n));
const gbParse = (s: string) => {
  if (s.trim() === "") return null;
  const n = Number(s);
  return Number.isFinite(n) && n >= 0 ? n : null;
};

export default function LibraryFilters({ rows, tiers, filters, onChange, onTagsChanged }: {
  rows: Artifact[]; tiers: Tier[]; filters: Filters; onChange: (f: Filters) => void;
  onTagsChanged: () => void; // a tag was renamed or deleted across the library
}) {
  const active = activeCount(filters);
  const list = chips(filters);
  const tags = tagsInUse(rows);
  const [managing, setManaging] = useState(false);
  return (
    <div className="library-filters">
      <details>
        <summary className="small">
          Filters{active > 0 ? ` (${active})` : ""}
        </summary>
        <div className="filter-groups">
          <Group title="Visibility">
            <label className="check small">
              <input type="checkbox" checked={filters.showSuperseded}
                     onChange={(e) => onChange({ ...filters, showSuperseded: e.target.checked })} />
              Show superseded
            </label>
          </Group>
          <Group title="Format">
            <Checks values={distinct(rows.map((a) => a.format))} chosen={filters.formats}
                    onToggle={(v) => onChange({ ...filters, formats: toggle(filters.formats, v) })} />
          </Group>
          <Group title="Model type">
            <Checks values={typesInUse(rows)} chosen={filters.types} label={typeName}
                    onToggle={(v) => onChange({ ...filters, types: toggle(filters.types, v) })} />
          </Group>
          <Group title="Quantization">
            <Checks values={distinct(rows.map((a) => a.quantization))} chosen={filters.quants}
                    onToggle={(v) => onChange({ ...filters, quants: toggle(filters.quants, v) })} />
          </Group>
          <Group title="On tier (verified copy)">
            <Checks values={[...tiers].sort((x, y) => x.level - y.level).map((t) => t.name)} chosen={filters.tiers}
                    onToggle={(v) => onChange({ ...filters, tiers: toggle(filters.tiers, v) })} />
          </Group>
          <Group title="Storage policy">
            <Checks values={distinct(rows.map((a) => a.storage_policy))} chosen={filters.policies}
                    onToggle={(v) => onChange({ ...filters, policies: toggle(filters.policies, v) })} />
          </Group>
          <Group title="Works with engine">
            <Checks values={distinct(rows.flatMap(worksWith))} chosen={filters.engines}
                    onToggle={(v) => onChange({ ...filters, engines: toggle(filters.engines, v) })} />
          </Group>
          <Group title="Tags">
            <Checks values={tags} chosen={tags.filter((t) => hasTag(filters.tags, t))}
                    onToggle={(v) => onChange(toggleTag(filters, v))} />
            {tags.length > 0 && (
              <button className="link small" aria-expanded={managing} onClick={() => setManaging(!managing)}>
                {managing ? "Done" : "Rename or delete tags"}
              </button>
            )}
          </Group>
          <Group title="Size (GB)">
            <label className="small">
              from{" "}
              <input type="number" min={0} step="any" className="size-input" aria-label="Smallest size in GB"
                     value={gbValue(filters.minGb)}
                     onChange={(e) => onChange({ ...filters, minGb: gbParse(e.target.value) })} />
            </label>
            <label className="small">
              to{" "}
              <input type="number" min={0} step="any" className="size-input" aria-label="Largest size in GB"
                     value={gbValue(filters.maxGb)}
                     onChange={(e) => onChange({ ...filters, maxGb: gbParse(e.target.value) })} />
            </label>
          </Group>
          <Group title="State (all chosen must hold)">
            {FLAGS.map((x) => (
              <label key={x.id} className="check small" title={x.hint}>
                <input type="checkbox" checked={filters.flags.includes(x.id)}
                       onChange={() => onChange({ ...filters, flags: toggle<Flag>(filters.flags, x.id) })} />
                {x.label}
              </label>
            ))}
          </Group>
        </div>
        {managing && tags.length > 0 && (
          <TagManager rows={rows} onChanged={(tag, to) => {
            onChange(followTag(filters, tag, to));
            onTagsChanged();
          }} />
        )}
      </details>
      {list.length > 0 && (
        <div className="filter-chips" aria-label="Active filters">
          {list.map((c) => (
            <button key={c.label} className="chip" onClick={() => onChange(c.remove(filters))}
                    title="Remove this filter" aria-label={`Remove filter ${c.label}`}>
              {c.label} <span aria-hidden="true">×</span>
            </button>
          ))}
          <button className="link small" onClick={() => onChange(emptyFilters())}>Clear all</button>
        </div>
      )}
    </div>
  );
}
