const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const scorer = require("../lib/seat_scorer.js");

function buildGrid({ rows = 10, cols = 15, aisleAfterCol = null, aisleGap = 38, bottomScreen = true, booked = new Set(), rowTiers = {} }) {
  const seats = [];
  const rowNames = "ABCDEFGHIJKLMNO".split("");
  let id = 0;

  for (let r = 0; r < rows; r++) {
    const rowName = rowNames[r];
    const tier = rowTiers[rowName] || "ELITE";
    const y = 100 + r * 38;
    for (let c = 1; c <= cols; c++) {
      const aisleOffset = aisleAfterCol && c > aisleAfterCol ? aisleGap : 0;
      const x = 60 + (c - 1) * 36 + aisleOffset;
      const label = `${rowName}${c}`;
      seats.push({
        dom_id: `bot-seat-${id++}`,
        label,
        x,
        y,
        width: 30,
        height: 30,
        is_available: !booked.has(label),
        row_label: rowName,
        tier_label: tier,
        semantic_attrs: `class ${tier}, row ${rowName}, column ${c}`
      });
    }
  }

  const screen = bottomScreen
    ? { x: 200, y: 100 + rows * 38 + 40, width: 300, height: 24, position: "bottom" }
    : { x: 200, y: 20, width: 300, height: 24, position: "top" };

  return { seats, screen };
}

describe("selectBestSeatGroup", () => {
  it("excludes Box, VIP, Recliner and picks middle-center seat", () => {
    const { seats, screen } = buildGrid({
      rows: 9,
      cols: 15,
      bottomScreen: true,
      rowTiers: { A: "RECLINER", B: "VIP", C: "BOX" }
    });

    const res = scorer.selectBestSeatGroup(seats, 1, {}, screen);
    assert.ok(res.winner);
    assert.equal(res.winner.tierLabel, "ELITE");
    assert.equal(res.winner.priorityTier, 1);
    assert.ok(["D", "E", "F", "G"].includes(res.winner.seat.row_label));
    assert.ok(res.winner.colRatio >= 0.3 && res.winner.colRatio <= 0.7);
    assert.equal(res.excludedTierCount, 45);
  });

  it("selects N adjacent seats in the same row without crossing booked seats", () => {
    const booked = new Set(["E8"]);
    const { seats, screen } = buildGrid({
      rows: 9,
      cols: 15,
      bottomScreen: true,
      booked
    });

    const res = scorer.selectBestSeatGroup(seats, 3, {}, screen);
    assert.ok(res.winner);
    assert.equal(res.winner.seats.length, 3);
    assert.ok(!res.winner.labels.includes("E8"));
    const rowsUsed = new Set(res.winner.seats.map((s) => s.row_label));
    assert.equal(rowsUsed.size, 1);
  });

  it("never bridges an aisle gap (even narrow 20px aisles) when picking adjacent multi-seats", () => {
    const allLabels = [];
    for (const r of ["A", "B", "C", "D", "E", "F", "G", "H", "I"]) {
      for (let c = 1; c <= 14; c++) {
        allLabels.push(`${r}${c}`);
      }
    }
    const open = new Set(["F6", "F7", "F8", "F9"]);
    const booked = new Set(allLabels.filter((l) => !open.has(l)));
    const { seats, screen } = buildGrid({
      rows: 9,
      cols: 14,
      aisleAfterCol: 7,
      aisleGap: 20,
      bottomScreen: true,
      booked
    });

    const res3 = scorer.selectBestSeatGroup(seats, 3, {}, screen);
    assert.equal(res3.winner, null);

    const res2 = scorer.selectBestSeatGroup(seats, 2, {}, screen);
    assert.ok(res2.winner);
    assert.deepEqual(res2.winner.labels, ["F6", "F7"]);
  });

  it("rejects duplicate overlapping seat coordinates in multi-seat blocks", () => {
    const seats = [
      { dom_id: "s1", label: "E6", x: 200, y: 200, width: 30, height: 30, is_available: true, row_label: "E", tier_label: "ELITE" },
      { dom_id: "s2", label: "E6-dup", x: 200, y: 200, width: 30, height: 30, is_available: true, row_label: "E", tier_label: "ELITE" },
      { dom_id: "s3", label: "E7", x: 236, y: 200, width: 30, height: 30, is_available: true, row_label: "E", tier_label: "ELITE" }
    ];
    const screen = { x: 100, y: 400, width: 300, height: 20, position: "bottom" };
    const res3 = scorer.selectBestSeatGroup(seats, 3, { outerWallExcludeRatio: 0 }, screen);
    assert.equal(res3.winner, null);
    const res2 = scorer.selectBestSeatGroup(seats, 2, { outerWallExcludeRatio: 0 }, screen);
    assert.ok(res2.winner);
    assert.deepEqual(res2.winner.labels, ["E6-dup", "E7"]);
  });

  it("supports up to 6 adjacent seats and excludes outer 15% wall columns in fallback", () => {
    const booked = new Set();
    for (const r of ["A", "B", "C", "D", "E", "F", "G", "H"]) {
      for (let c = 1; c <= 15; c++) booked.add(`${r}${c}`);
    }
    for (let c = 4; c <= 12; c++) booked.add(`I${c}`);
    const { seats: wallOnlySeats, screen } = buildGrid({
      rows: 9,
      cols: 15,
      bottomScreen: true,
      booked
    });

    const wallRes = scorer.selectBestSeatGroup(wallOnlySeats, 2, {}, screen);
    assert.equal(wallRes.winner, null);

    const { seats: openSeats, screen: openScreen } = buildGrid({
      rows: 9,
      cols: 16,
      bottomScreen: true
    });
    const res6 = scorer.selectBestSeatGroup(openSeats, 6, {}, openScreen);
    assert.ok(res6.winner);
    assert.equal(res6.winner.seats.length, 6);
    assert.equal(res6.winner.priorityTier, 1);
    assert.deepEqual(res6.winner.labels, ["E6", "E7", "E8", "E9", "E10", "E11"]);
  });
});
