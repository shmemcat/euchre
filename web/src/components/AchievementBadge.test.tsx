import { readFileSync } from "node:fs";
import path from "node:path";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it } from "vitest";
import { AchievementBadge } from "./AchievementBadge";
import { computeAchievements } from "@/lib/achievements";

it("uses a visible dark-mode border variable on achievement tooltip cards", () => {
   const stylesDir = path.resolve(__dirname, "../styles");
   const achievementsCss = readFileSync(
      path.join(stylesDir, "achievements.module.css"),
      "utf8"
   );
   const baseCss = readFileSync(path.join(stylesDir, "base_style.css"), "utf8");
   const darkTooltipBlock = achievementsCss.match(
      /:global\(html\[data-theme="dark"\]\)\s+\.tooltipCard\s*\{([^}]*)\}/
   )?.[1];
   expect(darkTooltipBlock).toBeTruthy();
   const bgVar = darkTooltipBlock?.match(/background:\s*var\((--[^)]+)\)/)?.[1];
   const borderVar = darkTooltipBlock?.match(
      /border-color:\s*var\((--[^)]+)\)/
   )?.[1];
   expect(bgVar).toBe("--mediumpink");
   expect(borderVar).toBeTruthy();
   expect(borderVar).not.toBe("--roundsummarydividers");

   const darkBaseBlock = baseCss.match(/\[data-theme="dark"\]\s*\{([^}]*)\}/)?.[1];
   expect(darkBaseBlock).toBeTruthy();
   const resolveToken = (token: string) =>
      darkBaseBlock?.match(new RegExp(`${token}:\\s*([^;]+);`))?.[1]?.trim();
   expect(resolveToken(borderVar!)).toBeTruthy();
   expect(resolveToken(borderVar!)).not.toBe(resolveToken(bgVar!));
});

it("hides a locked secret's name, icon and requirement, including its tooltip", async () => {
   const user = userEvent.setup();
   const badge = computeAchievements([]).find(
      (a) => a.id === "no_jack_required"
   )!;
   const { container } = render(<AchievementBadge achievement={badge} />);
   expect(screen.queryByText("No Jack Required")).not.toBeInTheDocument();
   expect(
      container.querySelector('[data-icon="question"]')
   ).toBeInTheDocument();
   await user.click(
      screen.getByRole("button", { name: "Secret achievement: Locked" })
   );
   expect(screen.queryByText(badge.description)).not.toBeInTheDocument();
   expect(
      screen.getAllByText("This is a secret achievement").length
   ).toBeGreaterThan(0);
});

it("reveals earned secrets and displays tier progression", () => {
   const all = computeAchievements([], ["no_jack_required"]);
   const badge = all.find((a) => a.id === "no_jack_required")!;
   const { rerender } = render(<AchievementBadge achievement={badge} />);
   expect(
      screen.getByRole("button", { name: "No Jack Required: Unlocked" })
   ).toBeInTheDocument();
   const tiered = all.find((a) => a.id === "lone_star")!;
   rerender(
      <AchievementBadge
         achievement={{ ...tiered, earned: true, tier: "silver" }}
      />
   );
   expect(
      screen.getByRole("button", { name: "Lone Star: Unlocked · silver" })
   ).toBeInTheDocument();
});
