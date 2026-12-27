import { useEffect, useId, useRef, useState, type FormEvent } from "react";

import type { JsonObject } from "../api/client";
import { CommandPicker, FolderPicker, SessionPicker } from "./Pickers";

type FieldKind = "string" | "integer" | "number" | "boolean" | "enum";

export interface Field {
  name: string;
  kind: FieldKind;
  required: boolean;
  options: string[];
  description?: string;
  defaultValue?: unknown;
  /** A picker the server asks for instead of free text: "runs" or "tests". */
  choices?: string;
}

interface PropertySchema {
  type?: string;
  enum?: string[];
  $ref?: string;
  anyOf?: PropertySchema[];
  description?: string;
  default?: unknown;
  ui_choices?: string;
}

const SCALARS: readonly string[] = ["string", "integer", "number", "boolean"];

function resolveRef(schema: Record<string, unknown>, prop: PropertySchema): PropertySchema {
  if (!prop.$ref) return prop;
  const name = prop.$ref.split("/").at(-1) ?? "";
  const defs = (schema.$defs ?? {}) as Record<string, PropertySchema>;
  return defs[name] ?? prop;
}

/** Supports the inputs operations use: str, int, float, bool, Literal enums and Optional forms. */
export function fieldsFromSchema(schema: Record<string, unknown>): Field[] {
  const properties = (schema.properties ?? {}) as Record<string, PropertySchema>;
  const required = new Set((schema.required ?? []) as string[]);
  return Object.entries(properties).map(([name, prop]) => {
    const variants = (prop.anyOf ?? [prop]).map((p) => resolveRef(schema, p));
    const main = variants.find((v) => v.type !== "null") ?? {};
    const base = {
      name,
      required: required.has(name),
      description: prop.description,
      defaultValue: prop.default,
      choices: prop.ui_choices,
    };
    if (main.enum) return { ...base, kind: "enum" as const, options: main.enum };
    if (!main.type || !SCALARS.includes(main.type)) {
      throw new Error(`unsupported input type for field "${name}"`);
    }
    return { ...base, kind: main.type as FieldKind, options: [] };
  });
}

/** `edits_only` → "Edits only". */
export function humanize(name: string): string {
  const words = name.replace(/_/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

type Values = Record<string, string | boolean>;

function initialValues(fields: Field[], initial: JsonObject | undefined): Values {
  return Object.fromEntries(
    fields.map((f) => {
      const value = initial && f.name in initial ? initial[f.name] : f.defaultValue;
      if (f.kind === "boolean") return [f.name, value === true];
      return [f.name, value == null ? "" : String(value)];
    }),
  );
}

function toInput(fields: Field[], values: Values): JsonObject {
  const input: JsonObject = {};
  for (const f of fields) {
    const raw = values[f.name];
    if (f.kind === "boolean") input[f.name] = raw === true;
    else if (raw === "") continue; // let the server apply the default or report a missing field
    else if (f.kind === "string" || f.kind === "enum") input[f.name] = raw;
    else input[f.name] = Number(raw);
  }
  return input;
}

interface Props {
  schema: Record<string, unknown>;
  busy: boolean;
  onSubmit: (input: JsonObject) => void;
  initial?: JsonObject;
  autoRun?: boolean;
}

export function OperationForm({ schema, busy, onSubmit, initial, autoRun }: Props) {
  const formId = useId();
  const fields = fieldsFromSchema(schema);
  const [values, setValues] = useState(() => initialValues(fields, initial));
  const autoRan = useRef(false);

  useEffect(() => {
    if (autoRun && !autoRan.current) {
      autoRan.current = true;
      onSubmit(toInput(fields, values));
    }
  });

  const submit = (event: FormEvent) => {
    event.preventDefault();
    onSubmit(toInput(fields, values));
  };
  const set = (name: string, value: string | boolean) => setValues((v) => ({ ...v, [name]: value }));

  const toggles = fields.filter((f) => f.kind === "boolean");
  const inputs = fields.filter((f) => f.kind !== "boolean");

  return (
    <form className={fields.length ? "card op-form" : "op-form op-form-bare"} onSubmit={submit}>
      {inputs.length > 0 && (
        <div className="field-grid">
          {inputs.map((f) => {
            const id = `${formId}-${f.name}`;
            const value = values[f.name] as string;
            const wide = f.choices !== undefined;
            return (
              <div key={f.name} className={`field${wide ? " field-wide" : ""}`}>
                <label htmlFor={id}>
                  {humanize(f.name)}
                  {f.required && <span className="required" aria-hidden="true"> *</span>}
                </label>
                {f.choices === "runs" ? (
                  <SessionPicker
                    id={id}
                    value={value}
                    onChange={(v) => set(f.name, v)}
                    required={f.required}
                    allowEmpty={!f.required && f.defaultValue == null}
                  />
                ) : f.choices === "tests" ? (
                  <CommandPicker
                    id={id}
                    run={String(values.run ?? "")}
                    value={value}
                    onChange={(v) => set(f.name, v)}
                    required={f.required}
                  />
                ) : f.choices === "folders" ? (
                  <FolderPicker
                    id={id}
                    value={value}
                    onChange={(v) => set(f.name, v)}
                    required={f.required}
                  />
                ) : f.kind === "enum" ? (
                  <select id={id} value={value} onChange={(e) => set(f.name, e.target.value)}>
                    {!f.required && <option value="">Any</option>}
                    {f.options.map((o) => (
                      <option key={o} value={o}>
                        {o}
                      </option>
                    ))}
                  </select>
                ) : (
                  <input
                    id={id}
                    type={f.kind === "string" ? "text" : "number"}
                    step={f.kind === "integer" ? 1 : "any"}
                    required={f.required}
                    value={value}
                    onChange={(e) => set(f.name, e.target.value)}
                  />
                )}
                {f.description && !f.choices && <small>{f.description}</small>}
              </div>
            );
          })}
        </div>
      )}
      <div className="form-actions">
        {toggles.map((f) => (
          <label key={f.name} className="toggle" title={f.description}>
            <input type="checkbox" checked={values[f.name] === true} onChange={(e) => set(f.name, e.target.checked)} />
            <span className="toggle-track" aria-hidden="true" />
            {humanize(f.name)}
          </label>
        ))}
        <button type="submit" className="btn btn-primary" disabled={busy}>
          {busy ? "Running…" : "Run"}
        </button>
      </div>
    </form>
  );
}
