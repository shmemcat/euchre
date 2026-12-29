import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

describe("web/nginx.conf asset caching", () => {
   const conf = readFileSync(path.resolve(__dirname, "../nginx.conf"), "utf8");

   it("uses a ^~ prefix block for /assets/ so static extension regexes cannot shadow immutable Vite bundles", () => {
      const assetsBlock = conf.match(/location\s+\^~\s+\/assets\/\s*\{[^}]*\}/);
      expect(assetsBlock).not.toBeNull();
      expect(assetsBlock![0]).toMatch(/try_files\s+\$uri\s+=404;/);
      expect(assetsBlock![0]).toMatch(
         /add_header\s+Cache-Control\s+['"]public, max-age=31536000, immutable['"];/
      );
      expect(conf).not.toMatch(/location\s+\/assets\/\s*\{/);
      expect(conf).toMatch(
         /location\s+~\*\s+\\\.\(\?:[^)]*js\|css[^)]*\)\$\s*\{[^}]*max-age=3600/
      );
   });
});
