# FoodNova — Mathematical models

This file explains every model FoodNova uses, the formula behind it, and where to see its numbers. In the web app, each scan has a **Mathematical models** panel that shows the same formulas with the actual values for that scan.

| § | Model | Where it runs | What it gives you |
|---|---|---|---|
| 1 | EWMA filter + hysteresis | Pi (`station.py`) | Reliable IR detection, no false triggers |
| 1b | Time-of-flight + median filter + hysteresis | Pi (`station.py`) | Ultrasonic distance detection |
| 1c | Linear pulse map + cosine motion profile | Pi (`station.py`) | Smooth servo open/close |
| 1d | DC motor current model + PWM ramp | Pi (`station.py`) | Gentle tray-motor start |
| 2 | Raster area + shoelace area | Web app | Plate coverage %, with a cross-check |
| 3 | Boundary-error propagation + Monte Carlo | Web app | 95% confidence interval for coverage |
| 4 | Second-moment ellipse fit | Web app | Plate size and camera tilt angle |
| 5 | Affine-invariant calibration | Web app | Food area in cm² |
| 6 | Volumetric mass model | Web app | Grams from density × thickness × area |
| 7 | Least-squares regression | Web app | Grams learned from your weighed scans |
| 8 | Before/after power law | Web app | Share of the served food left / eaten |
| 9 | Image statistics | Web app | Sharpness, brightness, glare check |
| 10 | Session statistics | Web app | Mean ± 95% CI, median, SD, per-food averages |

---

## 1. IR signal filter (EWMA + hysteresis)

A digital IR sensor flickers. Reflections, a hand that's halfway in, and electrical noise all make it flip, so using the raw pin directly gives false or missed triggers. The station samples the pin at *f* = 20 Hz and filters it.

**Indicator.** Let *L* be the level the pin reads when something is in front of the sensor (the "active level"). At each sample *t*:

  xₜ = 1 if the raw level equals *L*, otherwise 0

**Exponentially weighted moving average (EWMA):**

  sₜ = α·xₜ + (1 − α)·sₜ₋₁    with α = 0.35

**Hysteresis (Schmitt trigger).** The sensor counts as BLOCKED when sₜ ≥ 0.7, and as CLEAR again only when sₜ ≤ 0.3. The gap between 0.3 and 0.7 stops it chattering at the boundary.

**Response time.** From rest (s = 0), a steady blockage gives sₙ = 1 − (1 − α)ⁿ. Solving 1 − 0.65ⁿ ≥ 0.7 gives n = 3 samples ≈ **0.15 s**. A single noise spike only reaches s = 0.35 and never triggers. In the tests, 10% random flips caused zero false triggers.

**Auto polarity.** At start-up the pin is read for 2 s while the sensor is clear. The majority level is "idle", and the active level is the opposite one:

  L = 1 − mode(samples)

That's why FC-51 style modules (active LOW) and PIR / active-HIGH modules both work without changing any settings. The number of flips during calibration is also reported. More than 15% flips means a loose wire, a floating pin, or the sensitivity screw turned too high.

**One student = one cycle.** After a cycle, the sensor re-arms only once it has been CLEAR for 1 s.

Tuning options: `--ir-alpha`, `--ir-on`, `--ir-off`, `--ir-rate`. To watch the filter live: `python3 station.py --test-ir`.

### 1b. Ultrasonic distance (HC-SR04)

The sensor sends a 40 kHz ping. Its Echo pin stays HIGH for the round-trip time Δt.

  **d = c · Δt / 2**    (divided by 2 because the sound goes there and back)

  **c = 331.3 + 0.606·T** m/s    (speed of sound in air at T °C; c ≈ 349 m/s at 30 °C)

A 1 °C error in T changes *d* by only about 0.17%, so the default of 30 °C is fine indoors (`--temp-c` to change it).

**Median filter.** Ultrasonic readings have dropouts (no echo) and spikes (echoes off the wrong object). The station keeps the last 5 valid readings and uses their **median**. A median ignores up to 2 bad values out of 5, where an average would be pulled off by them. In the tests, 25% bad readings caused zero false triggers.

**Auto threshold and hysteresis.** At start-up the empty-scene distance *D₀* is measured for 2 s (the median of all readings). Then:

  detect when median ≤ d_on = clamp(0.6·D₀, 5 cm, 35 cm)

  clear when median ≥ d_off = 1.25·d_on

The gap between d_on and d_off stops it chattering when someone stands right at the edge. One student = one cycle, as in §1.

### 1c. Servo angle and smooth motion (SG90)

A hobby servo reads one pulse every 20 ms (50 Hz). The **pulse width** sets the angle, linearly:

  **w(θ) = w_min + (θ / 180°) · (w_max − w_min)**    with w_min = 500 µs and w_max = 2400 µs

That gives 0° = 500 µs, 90° = 1450 µs and 180° = 2400 µs.

Jumping straight to the target makes the servo jerk and draw a current spike. Instead the station moves it along a **cosine (ease-in-ease-out) profile** over T = |θ₁ − θ₀| / v (v = 180°/s, so 0.5 s for 90°):

  **θ(t) = θ₀ + (θ₁ − θ₀) · (1 − cos(π·t/T)) / 2**,  0 ≤ t ≤ T

Its speed θ'(t) = (θ₁ − θ₀)·π/(2T)·sin(π·t/T) is zero at the start and at the end, so it starts and stops gently. The peak speed is π/2 × the average speed, at the midpoint. The position is updated every servo frame (20 ms).

After the move, pulses are switched off, so there's no jitter or buzzing while it waits. Use `--servo-hold` to keep holding.

### 1d. DC motor soft start (L298N)

A brushed DC motor's current is

  **I = (V − K_e·ω) / R**

where V is the supply voltage, ω the shaft speed, K_e the back-EMF constant and R the winding resistance. At start-up ω = 0, so there's no back-EMF and the current is at its **highest: the stall current V/R**. That spike can make the battery voltage dip.

The station therefore ramps the PWM duty on ENA linearly over T_ramp = 0.4 s:

  **D(t) = D_max · min(1, t / T_ramp)**    (1 kHz PWM)

The average voltage the motor sees is about D·V, so the voltage rises as the motor gains speed, and the current spike is much smaller. After the run time T (5 s), IN1 = IN2 = ENA = 0 and the motor coasts to a stop. The motor is also stopped if the cycle fails or the station exits.

---

## 2. Coverage: raster area and shoelace area

Gemini returns each food patch and the inner plate as polygons in 0–1000 coordinates. These are converted to pixels with x_px = x·W/1000 and y_px = y·H/1000.

**Raster coverage (the reported value).** All polygons are drawn on a canvas (long side 1024 px, same aspect ratio as the photo). Then:

  C = |(F₁ ∪ F₂ ∪ … ∪ Fₙ) ∩ P| / |P|

Here P is the plate pixel set and Fᵢ is the pixel set of food region *i*. Counting the union means overlapping masks are counted once, and the intersection with P drops anything outside the plate.

**Shoelace area (exact polygon area).** For a polygon with vertices (xᵢ, yᵢ):

  A = ½ · | Σᵢ (xᵢ·yᵢ₊₁ − xᵢ₊₁·yᵢ) |

The analytic coverage Σ A(Fᵢ) / A(P) ignores clipping and overlap. If it differs a lot from the raster value, regions overlap or spill over the rim. On the sample plate the difference is < 0.01 percentage points.

---

## 3. Uncertainty of coverage

AI contours aren't exact, so the model assumes each traced boundary may be off from the true edge by a typical distance σ_b. The default is σ_b = 0.4% of the image's long side, about 8 px at 2048 px.

**First-order area error.** Moving a closed boundary of perimeter *P* outward by δ changes its area by about *P*·δ. So:

  σ_A = P · σ_b

**Propagation to C = A_f / A_p.** The food regions and the plate are treated as independent error sources:

  σ²(A_f) = Σᵢ (Pᵢ·σ_b)²    σ²(A_p) = (P_p·σ_b)²

  σ_C = C · √( σ²(A_f)/A_f² + σ²(A_p)/A_p² )

  **95% CI = C ± 1.96·σ_C**, clipped to the range 0–100%.

**Monte Carlo check.** Press "Verify with Monte Carlo" to repeat this N = 200 times:

1. Shift every polygon along its outward vertex normals by a random δ ~ N(0, σ_b).
2. Add independent vertex jitter ~ N(0, σ_b/2).
3. Re-rasterize the plate and the union of the food regions, then recompute C.

The panel shows the mean, the SD and the 2.5%–97.5% band, with a histogram. On the sample plate, the Monte Carlo SD was 1.51 points and the formula gave 1.58, a ratio of 0.95. The two agree.

Change σ_b in **Mathematical model settings**. With weighed scans, you can tune σ_b until the interval covers most of your measured values.

---

## 4. Plate shape and camera tilt (second-moment ellipse)

The covariance matrix of the plate pixels is

  Σ = [[σ_xx, σ_xy], [σ_xy, σ_yy]],  with eigenvalues λ₁ ≥ λ₂ = tr/2 ± √(tr²/4 − det)

For a uniformly filled ellipse with semi-axes *a* and *b*, the variance along an axis is a²/4. So:

  **a = 2√λ₁, b = 2√λ₂**, orientation φ = ½·atan2(2σ_xy, σ_xx − σ_yy)

A round plate photographed at angle θ from straight overhead looks like an ellipse with b/a = cos θ:

  **θ = arccos(b / a)**

The fill ratio A / (π·a·b) is close to 1.00 when the plate outline is a clean ellipse. Lower values mean the outline is ragged or the plate is partly cropped.

θ is very sensitive near 0°, because the gradient of arccos is infinite at 1. Values below about 5° are therefore within raster noise. The sample plate, which is a perfect circle, reads about 3°. Above 25° the app warns you to shoot from more directly overhead.

---

## 5. Calibration to cm² (affine invariance)

**Key fact.** Under a parallel (affine) projection, all areas in a plane are scaled by the same factor, so **ratios of areas are preserved**. Coverage C is a ratio of two areas in the plate's plane, so it doesn't need tilt correction. Only true perspective (a camera very close to the plate) breaks this, which is why θ is a quality check.

If you enter the plate's inner diameter *D*:

  A_plate = π·D²/4    A_food = C·A_plate    (its 95% CI = CI(C)·A_plate)

  pixel scale s = D / (2a) cm/px

The major axis *a* isn't foreshortened by tilt, so it gives the true diameter.

---

## 6. Volumetric mass model

  **m = Σᵢ ρ_c(i) · h_c(i) · Aᵢ**

- Aᵢ = region area in cm², using its non-overlapping (unique) area so nothing is counted twice
- h = mean layer thickness in cm
- ρ = bulk density in g/cm³, per food category

Regions marked `inedible_food_part` are excluded.

The default h and ρ values are **editable starting assumptions, not measured values**, for example staple h = 1.2 cm, ρ = 0.80 g/cm³. Replace them in Settings with values you measure: weigh a known area of each food. The panel shows every term, e.g. "45.6 cm² × 1.2 cm × 0.8 g/cm³ = 43.8 g".

---

## 7. Empirical mass model (least squares)

The volumetric model depends on assumptions. This one learns from your own data. For every scan with a **post-meal edible leftover (g)** scale reading, x = the edible food area (cm² if the plate diameter is set, otherwise % of the plate) and y = the measured grams.

**Model through the origin** (zero food area means zero grams):

  **m = k·A**, with k = Σxᵢyᵢ / Σxᵢ²

Statistics shown:

- residual SD: s = √( Σ(yᵢ − k·xᵢ)² / (n − 1) )
- SE(k) = s / √(Σxᵢ²)
- R² = 1 − SSE/SST, shown when n ≥ 3

**95% prediction interval** for a new scan with area x₀:

  ŷ ± t₀.₉₇₅, n−1 · s · √( 1 + x₀²/Σxᵢ² )

The t values come from a built-in Student-t table for df = 1–30, and 1.96 beyond that.

As a check, the app also fits a line with an intercept (y = b₀ + b₁x). If b₀ is far from 0, the relation isn't proportional for your setup.

In the test, three scans gave k = 1.253 g/cm² and R² = 0.999 (hand check: 31052 / 24778 = 1.253). The **Session analytics** chart plots the weighed scans, the fitted line, and the dashed 95% prediction band.

---

## 8. Before/after plate waste (power law)

Press **Set before** on the pre-meal scan in the history list. Every later scan is then compared with it:

  R = C_after / C_before    (area ratio; per food too, matched by name)

To turn area into an amount, assume volume ∝ area^γ:

- γ = 1: the food lies as a flat layer of constant thickness
- γ = 1.5: the leftovers are self-similar heaps; if length scales by λ, area scales by λ² and volume by λ³, so V ∝ A^(3/2)

  **W = R^γ** = estimated share of the served food left over    consumed = 1 − W

  If the served mass is known: m_left ≈ W · m_served

Choose γ in Settings. Compare against weighed leftovers to decide which γ fits your meals.

---

## 9. Image-quality statistics

These are computed in the browser on a 512 px copy of the photo, before anything is sent to Gemini.

- Luminance (Rec. 709): Y = 0.2126 R + 0.7152 G + 0.0722 B
- Brightness = mean(Y), RMS contrast = SD(Y)
- **Sharpness = Var(∇²Y)**, using the Laplacian kernel [[0, 1, 0], [1, −4, 1], [0, 1, 0]]. Blur removes high frequencies, so the variance drops.
- Glare = share of pixels with Y ≥ 250; dark = share with Y ≤ 10

The app warns when sharpness < 35, glare > 3%, or brightness < 55 or > 215. These thresholds are practical starting points, not standards.

---

## 10. Session statistics

Across all scans in the session:

- mean coverage x̄, with SD s = √( Σ(xᵢ − x̄)² / (n − 1) )
- **95% CI of the mean** = x̄ ± t₀.₉₇₅, n−1 · s/√n
- median (linear-interpolated quantile), minimum and maximum
- average coverage per food label, shown as a bar chart

---

## Assumptions and limits

- Gemini's polygons are the only source of shape. All the models measure *those* polygons, so systematic AI errors, such as consistently missing thin sauce, aren't captured by σ_b.
- Coverage is an image-plane ratio. It is tilt-invariant only under parallel projection.
- Mass models need calibration. The volumetric model needs good ρ and h values; the regression model needs weighed scans from the same kind of plate and food.
- The independence assumption in §3 makes the interval slightly optimistic if all boundaries are biased the same way.
