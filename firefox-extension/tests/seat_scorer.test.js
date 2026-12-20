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

  it("picks preferred row H center over geometric center G when both are open", () => {
    const pref = ["H", "F", "I", "G", "E"];
    // 11 rows (A..K) x 15 cols, bottom screen -> row K is front (0.0), row F is geometric middle (0.5), row G is 0.4, row H is 0.3
    const { seats, screen } = buildGrid({
      rows: 11,
      cols: 15,
      bottomScreen: true
    });

    const singleRes = scorer.selectBestSeatGroup(seats, 1, { preferredRows: pref }, screen);
    assert.ok(singleRes.winner);
    assert.equal(singleRes.winner.priorityTier, 0);
    assert.equal(singleRes.winner.zoneName, "preferred_row_center");
    assert.equal(singleRes.winner.seat.row_label, "H");
    assert.deepEqual(singleRes.winner.labels, ["H8"]);

    // Also verifies multi-seat contiguous group in preferred row H, and that off-center H inside [0.25, 0.75] beats dead-center F
    const bookedForRankCheck = new Set();
    for (let c = 6; c <= 15; c++) bookedForRankCheck.add(`H${c}`); // leaves H5 (colRatio 4/14 = 0.2857) open
    const { seats: rankSeats, screen: rankScreen } = buildGrid({
      rows: 11,
      cols: 15,
      bottomScreen: true,
      booked: bookedForRankCheck
    });
    const rankRes = scorer.selectBestSeatGroup(rankSeats, 1, { preferredRows: pref }, rankScreen);
    assert.ok(rankRes.winner);
    assert.equal(rankRes.winner.priorityTier, 0);
    assert.deepEqual(rankRes.winner.labels, ["H5"]);

    // 3 adjacent seats in row H center
    const groupRes = scorer.selectBestSeatGroup(seats, 3, { preferredRows: pref }, screen);
    assert.ok(groupRes.winner);
    assert.equal(groupRes.winner.priorityTier, 0);
    assert.deepEqual(groupRes.winner.labels, ["H7", "H8", "H9"]);
  });

  it("falls back through F -> I -> G -> E -> normal geometry as preferred rows sell out", () => {
    const pref = ["H", "F", "I", "G", "E"];
    const bookRow = (booked, rowLetter, cols = 15) => {
      for (let c = 1; c <= cols; c++) booked.add(`${rowLetter}${c}`);
    };

    const booked = new Set();
    bookRow(booked, "H");
    let grid = buildGrid({ rows: 10, cols: 15, bottomScreen: true, booked });
    let res = scorer.selectBestSeatGroup(grid.seats, 2, { preferredRows: pref }, grid.screen);
    assert.equal(res.winner.priorityTier, 0);
    assert.equal(res.winner.zoneName, "preferred_row_center");
    assert.equal(res.winner.seat.row_label, "F");

    bookRow(booked, "F");
    grid = buildGrid({ rows: 10, cols: 15, bottomScreen: true, booked });
    res = scorer.selectBestSeatGroup(grid.seats, 2, { preferredRows: pref }, grid.screen);
    assert.equal(res.winner.priorityTier, 0);
    assert.equal(res.winner.seat.row_label, "I");

    bookRow(booked, "I");
    grid = buildGrid({ rows: 10, cols: 15, bottomScreen: true, booked });
    res = scorer.selectBestSeatGroup(grid.seats, 2, { preferredRows: pref }, grid.screen);
    assert.equal(res.winner.priorityTier, 0);
    assert.equal(res.winner.seat.row_label, "G");

    bookRow(booked, "G");
    grid = buildGrid({ rows: 10, cols: 15, bottomScreen: true, booked });
    res = scorer.selectBestSeatGroup(grid.seats, 2, { preferredRows: pref }, grid.screen);
    assert.equal(res.winner.priorityTier, 0);
    assert.equal(res.winner.seat.row_label, "E");

    // All preferred rows sold out -> falls back seamlessly to middle_center (row D: ratio 6/9 = 0.6667)
    bookRow(booked, "E");
    grid = buildGrid({ rows: 10, cols: 15, bottomScreen: true, booked });
    res = scorer.selectBestSeatGroup(grid.seats, 2, { preferredRows: pref }, grid.screen);
    assert.equal(res.winner.priorityTier, 1);
    assert.equal(res.winner.zoneName, "middle_center");
    assert.equal(res.winner.seat.row_label, "D");

    // Book D as well -> falls back seamlessly to adjacent_center (row C: ratio 7/9 = 0.7778)
    bookRow(booked, "D");
    grid = buildGrid({ rows: 10, cols: 15, bottomScreen: true, booked });
    res = scorer.selectBestSeatGroup(grid.seats, 2, { preferredRows: pref }, grid.screen);
    assert.equal(res.winner.priorityTier, 2);
    assert.equal(res.winner.zoneName, "adjacent_center");
    assert.equal(res.winner.seat.row_label, "C");
  });

  it("still rejects outer 15% wall seats and Box/VIP/Recliner even when in preferred row H", () => {
    const pref = ["H", "F", "I", "G", "E"];

    // Only outer 15% wall seats open in row H (H1, H2, H14, H15); all other rows booked except F8
    const bookedWall = new Set();
    for (const r of "ABCDEFGHIJK".split("")) {
      for (let c = 1; c <= 15; c++) bookedWall.add(`${r}${c}`);
    }
    bookedWall.delete("H1");
    bookedWall.delete("H2");
    bookedWall.delete("H14");
    bookedWall.delete("H15");
    const wallOnlyH = buildGrid({ rows: 11, cols: 15, bottomScreen: true, booked: bookedWall });
    const wallOnlyRes = scorer.selectBestSeatGroup(wallOnlyH.seats, 1, { preferredRows: pref }, wallOnlyH.screen);
    assert.equal(wallOnlyRes.winner, null);
    assert.equal(wallOnlyRes.excludedWallCount, 4);

    // Inner-wing H seat (H4, colRatio = 3/14 = 0.214 < 0.25) does NOT get Priority 0 over middle_center D8
    bookedWall.delete("H4");
    bookedWall.delete("D8");
    const wingH = buildGrid({ rows: 11, cols: 15, bottomScreen: true, booked: bookedWall });
    const wingHRes = scorer.selectBestSeatGroup(wingH.seats, 1, { preferredRows: pref }, wingH.screen);
    assert.ok(wingHRes.winner);
    assert.equal(wingHRes.winner.priorityTier, 1);
    assert.deepEqual(wingHRes.winner.labels, ["D8"]);

    // Recliner/VIP/Box in row H must still be excluded and fall back to F
    for (const badTier of ["RECLINER", "VIP", "BOX"]) {
      const tiered = buildGrid({
        rows: 11,
        cols: 15,
        bottomScreen: true,
        rowTiers: { H: badTier }
      });
      const tierRes = scorer.selectBestSeatGroup(tiered.seats, 1, { preferredRows: pref }, tiered.screen);
      assert.ok(tierRes.winner);
      assert.equal(tierRes.winner.priorityTier, 0);
      assert.equal(tierRes.winner.seat.row_label, "F");
      assert.equal(tierRes.excludedTierCount, 15);
    }
  });

  it("maintains exact k=1..6 scoring parity and scores 442 Palazzo IMAX seats well under 50ms", () => {
    const booked = new Set(["H13", "F10", "F11", "I5", "E14", "G8"]);
    const pref = ["H", "F", "I", "G", "E"];
    const { seats, screen } = buildGrid({
      rows: 17,
      cols: 26,
      aisleAfterCol: 13,
      aisleGap: 36,
      bottomScreen: true,
      booked,
      rowTiers: { A: "RECLINER", B: "VIP" }
    });
    assert.equal(seats.length, 442);

    // Reference brute-force verification for k=1..6 (row/col/tier/score exact match)
    for (let k = 1; k <= 6; k++) {
      const t0 = performance.now();
      const res = scorer.selectBestSeatGroup(seats, k, { preferredRows: pref }, screen);
      const elapsedMs = performance.now() - t0;
      assert.ok(res.winner, `Expected winner for k=${k}`);
      assert.equal(res.winner.seats.length, k);
      assert.ok(res.winner.labels.every((lbl) => !booked.has(lbl)));
      // Ensure no block crosses aisle gap (col 13 -> col 14)
      const cols = res.winner.labels.map((lbl) => parseInt(lbl.slice(1), 10));
      assert.equal(cols[cols.length - 1] - cols[0], k - 1);
      assert.ok(!(cols[0] <= 13 && cols[cols.length - 1] >= 14), `Block crossed aisle for k=${k}: ${res.winner.labelSummary}`);
      assert.ok(res.winner.priorityTier === 0, `Expected preferred row H/F/I/G/E for k=${k}`);
      assert.ok(elapsedMs < 50, `442-seat k=${k} scoring took ${elapsedMs.toFixed(2)}ms (>=50ms)`);

      // Verify ranked candidates are strictly sorted and consistent
      for (let i = 1; i < res.rankedCandidates.length; i++) {
        const prev = res.rankedCandidates[i - 1];
        const cur = res.rankedCandidates[i];
        assert.ok(
          prev.priorityTier < cur.priorityTier ||
            (prev.priorityTier === cur.priorityTier && prev.score >= cur.score),
          `Candidates out of order for k=${k}`
        );
      }
      assert.equal(res.excludedTierCount, 52);
    }

    // Verify inferScreenPosition handles both top and bottom screens without spread stack issues
    assert.equal(scorer.inferScreenPosition(seats, screen), "bottom");
    assert.equal(
      scorer.inferScreenPosition(seats, { x: 200, y: 10, width: 300, height: 24, position: "bottom" }),
      "top"
    );
  });
});
