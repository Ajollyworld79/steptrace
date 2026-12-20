// macOS /Users/<name>, Linux /home/<name>, Windows C:\Users\<name>. A user name never
// starts with a dot, so `/home/.cache` is not a home directory.
const HOME = /^(?:\/(?:Users|home)\/[^/.][^/]*|[A-Za-z]:\\Users\\[^\\.][^\\]*)(?=[\\/]|$)/;
const HOME_IN_TEXT = /(?<![\w.~/\\-])(?:\/(?:Users|home)\/[^/\s.][^/\s]*(?=\/)|[A-Za-z]:\\Users\\[^\\\s.][^\\\s]*(?=\\))/g;

/** The last part of a path, with either separator. */
export function baseName(path: string): string {
  return path.split(/[\\/]/).at(-1) ?? path;
}

/** A path for display: `~/…` under a home directory, so screenshots carry no user name. */
export function shownPath(path: string | null | undefined): string {
  return path ? path.replace(HOME, "~") : "-";
}

/** Free text (a step summary) with home directories shown as `~`. */
export function shownText(text: string): string {
  return text.replace(HOME_IN_TEXT, "~");
}
