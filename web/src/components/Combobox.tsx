import { useId, useMemo, useRef, useState, type KeyboardEvent } from "react";

export interface Option {
  value: string;
  label: string;
  detail?: string;
  badge?: string;
}

interface Props {
  id?: string;
  /** Accessible name when there is no visible <label for>. */
  ariaLabel?: string;
  value: string;
  onChange: (value: string) => void;
  options: Option[];
  /**
   * "free": the text is the value and options are suggestions (commands).
   * "select": options are the choices; typed text only searches them (sessions).
   */
  mode: "free" | "select";
  placeholder?: string;
  loading?: boolean;
  required?: boolean;
}

const MAX_SHOWN = 200;

function matches(option: Option, query: string): boolean {
  const hay = `${option.label} ${option.detail ?? ""} ${option.value}`.toLowerCase();
  return query
    .toLowerCase()
    .split(/\s+/)
    .every((term) => hay.includes(term));
}

/** A text input with a searchable dropdown, keyboard navigation and ARIA combobox roles. */
export function Combobox({ id, ariaLabel, value, onChange, options, mode, placeholder, loading, required }: Props) {
  const listId = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);

  const selected = options.find((o) => o.value === value);
  const shown = useMemo(() => {
    const q = mode === "free" ? (options.some((o) => o.value === value) ? "" : value) : query;
    return (q.trim() ? options.filter((o) => matches(o, q)) : options).slice(0, MAX_SHOWN);
  }, [options, query, value, mode]);

  const choose = (option: Option) => {
    onChange(option.value);
    setQuery("");
    setOpen(false);
  };

  const onKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!open) return setOpen(true);
      const step = e.key === "ArrowDown" ? 1 : -1;
      setActive((a) => (shown.length ? (a + step + shown.length) % shown.length : 0));
    } else if (e.key === "Enter" && open) {
      const option = shown[active];
      if (option) {
        e.preventDefault();
        choose(option);
      } else if (mode === "select" && query.trim()) {
        e.preventDefault(); // a pasted id that is not in the list
        onChange(query.trim());
        setOpen(false);
      }
    } else if (e.key === "Escape") {
      setOpen(false);
    }
  };

  const text = mode === "free" ? value : open ? query : (selected?.label ?? value);

  return (
    <div className={`combobox combobox-${mode}${open ? " is-open" : ""}`}>
      <input
        ref={inputRef}
        id={id}
        type="text"
        role="combobox"
        aria-label={ariaLabel}
        aria-expanded={open}
        aria-controls={listId}
        aria-autocomplete="list"
        aria-activedescendant={open && shown[active] ? `${listId}-${active}` : undefined}
        autoComplete="off"
        spellCheck={false}
        required={required}
        placeholder={placeholder}
        value={text}
        onFocus={() => {
          setActive(0);
          setOpen(true);
        }}
        onClick={() => setOpen(true)}
        onBlur={() => setOpen(false)}
        onChange={(e) => {
          if (mode === "free") onChange(e.target.value);
          else setQuery(e.target.value);
          setActive(0);
          setOpen(true);
        }}
        onKeyDown={onKeyDown}
      />
      <button
        type="button"
        className="combobox-toggle"
        tabIndex={-1}
        aria-label="Show options"
        onMouseDown={(e) => {
          e.preventDefault();
          if (open) setOpen(false);
          else inputRef.current?.focus();
        }}
      >
        <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
          <path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" strokeWidth="1.6" />
        </svg>
      </button>
      {open && (
        <ul id={listId} role="listbox" className="combobox-list">
          {loading && <li className="combobox-empty">Loading…</li>}
          {!loading && shown.length === 0 && (
            <li className="combobox-empty">
              {mode === "free" ? "No suggestions; type your own." : "No match. Press Enter to use the text as an id."}
            </li>
          )}
          {shown.map((o, i) => (
            <li
              key={o.value}
              id={`${listId}-${i}`}
              role="option"
              aria-selected={o.value === value}
              className={`combobox-option${i === active ? " is-active" : ""}`}
              onMouseDown={(e) => e.preventDefault()}
              onMouseEnter={() => setActive(i)}
              onClick={() => choose(o)}
            >
              <span className="combobox-label">
                {o.badge && <span className={`agent-badge agent-${o.badge}`}>{o.badge}</span>}
                {o.label}
              </span>
              {o.detail && <span className="combobox-detail">{o.detail}</span>}
            </li>
          ))}
        </ul>
      )}
      {mode === "select" && selected?.detail && <span className="combobox-hint">{selected.detail}</span>}
    </div>
  );
}
