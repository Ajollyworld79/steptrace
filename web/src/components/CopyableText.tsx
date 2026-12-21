import { useState } from "react";

/** Markdown to take elsewhere: a copy button above the plain text. */
export function CopyableText({ text }: { text: string }) {
  const [status, setStatus] = useState("");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setStatus("Copied");
    } catch {
      // Browsers only offer the clipboard on localhost and https.
      setStatus("Could not copy; select the text instead");
    }
  };
  return (
    <>
      <p>
        <button type="button" className="btn btn-small" onClick={copy}>
          Copy as Markdown
        </button>{" "}
        <span className="muted small" role="status">
          {status}
        </span>
      </p>
      <pre className="selectable">{text}</pre>
    </>
  );
}
