import { Marked } from "marked";

// The guide is docs/user-guide.md, built into the page: one text for the repository and the UI.
import guide from "../../../docs/user-guide.md?raw";

/** GitHub's heading anchors, so the guide's own links (#the-web-ui-…) work in both places. */
function slug(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s-]/gu, "")
    .trim()
    .replace(/\s/g, "-");
}

const markdown = new Marked({
  renderer: {
    heading({ tokens, depth, text }) {
      return `<h${depth} id="${slug(text)}">${this.parser.parseInline(tokens)}</h${depth}>\n`;
    },
  },
});

// Our own file, bundled at build time: not user input, so rendering it as HTML is safe.
const html = markdown.parse(guide, { async: false });

export function GuideView() {
  return <article className="card guide" dangerouslySetInnerHTML={{ __html: html }} />;
}
