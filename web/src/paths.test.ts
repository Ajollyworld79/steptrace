import { describe, expect, it } from "vitest";

import { baseName, shownPath, shownText } from "./paths";

describe("paths", () => {
  it("shows home directories as ~", () => {
    expect(shownPath("/Users/ann/.steptrace/demo")).toBe("~/.steptrace/demo");
    expect(shownPath("/home/ann")).toBe("~");
    expect(shownPath("/tmp/Users/ann/x")).toBe("/tmp/Users/ann/x");
    expect(shownPath("/home/.steptrace/x")).toBe("/home/.steptrace/x");
    expect(shownPath(null)).toBe("-");
  });

  it("rewrites every home path in free text, and only those", () => {
    expect(shownText("diff /Users/ann/a.py /home/bob/b.py")).toBe("diff ~/a.py ~/b.py");
    expect(shownText("cat ./Users/ann/x /srv/home/ann/y")).toBe("cat ./Users/ann/x /srv/home/ann/y");
  });

  it("handles Windows paths", () => {
    expect(shownPath("C:\\Users\\ann\\proj")).toBe("~\\proj");
    expect(shownPath("D:\\work\\Users\\ann")).toBe("D:\\work\\Users\\ann");
    expect(shownText("type C:\\Users\\ann\\a.py")).toBe("type ~\\a.py");
    expect(baseName("C:\\Users\\ann\\proj")).toBe("proj");
    expect(baseName("/home/ann/proj")).toBe("proj");
  });
});
