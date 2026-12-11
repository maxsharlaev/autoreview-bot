import { useEffect, useRef } from "react";
import type { SpaceItem } from "@/lib/api";

export function SpacePicker({
  spaces,
  selected,
  onChange,
}: {
  spaces: SpaceItem[];
  selected: string[];
  onChange: (ids: string[]) => void;
}) {
  const menu = useRef<HTMLDetailsElement>(null);
  const trigger = useRef<HTMLElement>(null);
  const all = selected.length === 0;
  const single = selected.length === 1 ? spaces.find((space) => String(space.id) === selected[0]) : undefined;
  const label = all ? "All spaces" : single?.login ?? `${selected.length} selected`;

  useEffect(() => {
    function closeOutside(event: PointerEvent) {
      if (menu.current?.open && event.target instanceof Node && !menu.current.contains(event.target)) {
        menu.current.open = false;
      }
    }
    document.addEventListener("pointerdown", closeOutside);
    return () => document.removeEventListener("pointerdown", closeOutside);
  }, []);

  return (
    <details
      className="space-picker"
      ref={menu}
      onKeyDown={(event) => {
        if (event.key === "Escape" && menu.current?.open) {
          menu.current.open = false;
          trigger.current?.focus();
        }
      }}
    >
      <summary ref={trigger} className="space-picker-trigger">
        <span className="space-picker-label">Space</span>
        <span className="space-picker-value">{label}</span>
        <span className="space-picker-chevron" aria-hidden="true" />
      </summary>
      <div className="space-picker-menu" role="group" aria-label="Repository spaces">
        <label className="space-picker-option space-picker-all">
          <input type="checkbox" checked={all} disabled={all} onChange={() => onChange([])} />
          <span>All spaces</span>
        </label>
        {spaces.map((space) => {
          const id = String(space.id);
          const checked = selected.includes(id);
          return (
            <label key={id} className="space-picker-option">
              <input
                type="checkbox"
                aria-label={`${space.login} ${space.type}`}
                checked={checked}
                onChange={() => onChange(checked ? selected.filter((value) => value !== id) : [...selected, id])}
              />
              <span className="space-picker-name">{space.login}</span>
              <span className="space-picker-kind">{space.type}</span>
            </label>
          );
        })}
      </div>
    </details>
  );
}
