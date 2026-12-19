//! Subpixel scan conversion for the compact window. Each edge is split at
//! scanlines and then column boundaries. The integrated trapezoids form a
//! difference array of signed pixel areas, including overlaps at bevels.
use std::ops::{Add, Mul, Sub};

#[derive(Clone, Copy, Default, PartialEq, Debug)]
pub(crate) struct Point(pub f64, pub f64);

impl Add for Point {
    type Output = Self;
    fn add(self, p: Self) -> Self {
        Self(self.0 + p.0, self.1 + p.1)
    }
}
impl Sub for Point {
    type Output = Self;
    fn sub(self, p: Self) -> Self {
        Self(self.0 - p.0, self.1 - p.1)
    }
}
impl Mul<f64> for Point {
    type Output = Self;
    fn mul(self, k: f64) -> Self {
        Self(self.0 * k, self.1 * k)
    }
}
impl Point {
    fn cross(self, v: Self) -> f64 {
        self.0 * v.1 - self.1 * v.0
    }
    fn dot(self, v: Self) -> f64 {
        self.0 * v.0 + self.1 * v.1
    }
    fn l1(self) -> f64 {
        self.0.abs() + self.1.abs()
    }
    pub(super) fn normal(self) -> Self {
        Self(self.1, -self.0) * (1.0 / self.dot(self).sqrt().max(1e-10))
    }
    fn bisect(self, next: Self) -> Self {
        (self + next) * (1.0 / (1.0 + self.dot(next)).max(0.125))
    }
}

// A straight edge uses coincident endpoint handles.
#[derive(Clone, Copy)]
struct Cubic(Point, Point, Point, Point);

impl Cubic {
    fn bisect(self) -> [Self; 2] {
        let Self(a, b, c, d) = self;
        let (ab, bc, cd) = ((a + b) * 0.5, (b + c) * 0.5, (c + d) * 0.5);
        let (u, v) = ((ab + bc) * 0.5, (bc + cd) * 0.5);
        let mid = (u + v) * 0.5;
        [Self(a, ab, u, mid), Self(mid, v, cd, d)]
    }

    fn flatten(self, tolerance: f64, points: &mut Vec<Point>, depth: u8) {
        let Self(a, b, c, d) = self;
        let v = d - a;
        let deviation = if v.l1() <= 1.0 {
            (b - a).l1() + (c - a).l1()
        } else {
            (v.cross(b - a).abs() + v.cross(c - a).abs()) / v.l1()
        };
        if depth == 0 || (b == a && c == d) || deviation < tolerance {
            points.push(d);
        } else {
            for half in self.bisect() {
                half.flatten(tolerance, points, depth - 1)
            }
        }
    }

    // Offset the three control polygon segments by one normal, then
    // intersect adjacent parallels. Subdivide where the offset is no
    // longer perpendicular to the curve or strays far from unit length.
    fn outline(self, radius: f64, edges: &mut Vec<Self>, depth: u8) {
        let Self(a, b, c, d) = self;
        if b == a && c == d {
            let n = (d - a).normal() * radius;
            edges.push(Self(a + n, a + n, d + n, d + n));
            return;
        }
        let (u, v, w) = (b - a, c - b, d - c);
        let (p, q, r) = (u.normal(), v.normal(), w.normal());
        let (s, t) = (p.bisect(q), q.bisect(r));
        let unstable = |x: f64| {
            let y = 1.0 - x;
            let delta = (p * y + s * (3.0 * x)) * (y * y) + (r * x + t * (3.0 * y)) * (x * x);
            let tangent = u * (y * y) + v * (x * y) + w * (x * x);
            (delta.dot(delta) - 1.0).abs() > 0.25 || delta.dot(tangent).abs() > 0.25 * tangent.l1()
        };
        if depth > 0 && [0.25, 0.5, 0.75].into_iter().any(unstable) {
            for half in self.bisect() {
                half.outline(radius, edges, depth - 1)
            }
        } else {
            edges.push(Self(
                a + p * radius,
                b + s * radius,
                c + t * radius,
                d + r * radius,
            ))
        }
    }
}

pub(crate) struct Path {
    last: Point,
    edges: Vec<Cubic>,
}
impl Path {
    pub fn start(p: Point) -> Self {
        Self {
            last: p,
            edges: Vec::new(),
        }
    }
    pub fn line(&mut self, end: Point) {
        if end != self.last {
            self.curve(self.last, end, end);
        }
    }
    pub fn curve(&mut self, p: Point, q: Point, end: Point) {
        self.edges.push(Cubic(self.last, p, q, end));
        self.last = end;
    }
    fn offset(&self, radius: f64, reverse: bool) -> Self {
        let mut edges = Vec::new();
        let mut corners = Vec::with_capacity(self.edges.len());
        for edge in &self.edges {
            edge.outline(radius, &mut edges, 8);
            corners.push((edges.len() - 1, edge.3))
        }
        let mut corners = corners.into_iter().peekable();
        let mut path = Path::start(edges[0].0);
        for (i, segment) in edges.iter().enumerate() {
            if i > 0 {
                path.line(segment.0);
            }
            path.curve(segment.1, segment.2, segment.3);
            // Concave junctions overlap. Join through the original vertex
            // so the two cross-sections cover the full inner corner.
            if let Some((_, p)) = corners.next_if(|(index, _)| *index == i) {
                let next = edges[(i + 1) % edges.len()].0;
                if (segment.3 - p).cross(next - p) * radius < 0.0 {
                    path.line(p)
                }
            }
        }
        path.line(path.edges[0].0);
        if reverse {
            path.edges.reverse();
            for v in &mut path.edges {
                *v = Cubic(v.3, v.2, v.1, v.0)
            }
        }
        path
    }
    fn vertices(&self, scale: f64) -> Vec<Point> {
        let mut out = vec![self.edges[0].0];
        for edge in &self.edges {
            edge.flatten(0.25 / scale, &mut out, 10);
        }
        out
    }
}

type Rgba = [u8; 4];
pub(crate) struct Surface {
    pub pixels: Vec<Rgba>,
    pub scale: f64,
    width: usize,
    height: usize,
    areas: Vec<i32>,
    from: usize,
    to: usize,
    clip: [usize; 4],
}

// Convert coordinates to a 26.6 outline. Intersections inside each pixel
// keep two extra fractional bits until the final area integral.
const U: i32 = 256;
fn divide(mut a: i32, mut b: i32, x: i32, y: i32, mut apply: impl FnMut(i32, i32, i32, i32)) {
    let sign = (x - a).signum();
    let mut at = if sign > 0 {
        (a.div_euclid(U) + 1) * U
    } else {
        (a - 1).div_euclid(U) * U
    };
    let (origin, base) = (a, b);
    while (x - at) * sign > 0 {
        let progress = (at - origin) * sign;
        let delta = (i64::from(progress) * i64::from(y - base))
            .div_euclid(i64::from((x - origin).abs())) as i32;
        apply(a, b, at, base + delta);
        a = at;
        b = base + delta;
        at += sign * U;
    }
    apply(a, b, x, y);
}
fn scale8(v: u8, k: u8) -> u8 {
    ((u16::from(v) * u16::from(k) + 127) / 255) as u8
}
fn over(dst: &mut Rgba, src: Rgba, coverage: u8) {
    let paint = src.map(|v| scale8(v, coverage));
    for (c, k) in dst.iter_mut().zip(paint) {
        *c = k + scale8(*c, 255 - paint[3]);
    }
}
impl Surface {
    pub fn new(width: usize, height: usize, scale: f64) -> Self {
        Self {
            pixels: vec![[0; 4]; width * height],
            scale,
            width,
            height,
            areas: vec![0; width * height],
            from: height,
            to: 0,
            clip: [0, 0, width, height],
        }
    }
    pub fn clip(&mut self, left: f64, top: f64, right: f64, bottom: f64) {
        self.clip = [left, top, right, bottom].map(|v| (v * self.scale).round() as usize);
    }
    fn add(&mut self, path: &Path, dy: f64) {
        let fixed = |v: f64| (v * self.scale * 64.0).round() as i32 * 4;
        let points = path.vertices(self.scale);
        let w = self.width as i32;
        for e in points.windows(2) {
            if e[0].1 == e[1].1 {
                continue;
            }
            divide(
                fixed(e[0].1 + dy),
                fixed(e[0].0),
                fixed(e[1].1 + dy),
                fixed(e[1].0),
                |v, a, t, b| {
                    let y = v.min(t).div_euclid(U) as usize;
                    if y >= self.height || y < self.clip[1] || y >= self.clip[3] {
                        return;
                    }
                    self.from = self.from.min(y);
                    self.to = self.to.max(y + 1);
                    let row = &mut self.areas[y * self.width..][..self.width];
                    divide(a, v, b, t, |l, top, r, bottom| {
                        let x = l.min(r).div_euclid(U);
                        let area = (r + l - 2 * x * U) * (bottom - top);
                        if x < w {
                            row[x.max(0) as usize] += 2 * U * (bottom - top) - area
                        }
                        if x + 1 < w {
                            row[(x + 1).max(0) as usize] += area
                        }
                    });
                },
            );
        }
    }
    fn paint(&mut self, mut color: Rgba) {
        let alpha = color[3];
        for c in &mut color[..3] {
            *c = scale8(*c, alpha)
        }
        for y in self.from..self.to {
            let mut sum = 0;
            let begin = y * self.width;
            for i in begin..begin + self.width {
                sum += std::mem::take(&mut self.areas[i]);
                if sum != 0 && (self.clip[0]..self.clip[2]).contains(&(i - begin)) {
                    let coverage = (sum >> 9).unsigned_abs().min(255) as u8;
                    over(&mut self.pixels[i], color, coverage);
                }
            }
        }
        self.from = self.height;
        self.to = 0;
    }
    pub fn fill(&mut self, path: &Path, dy: f64, color: Rgba) {
        self.add(path, dy);
        self.paint(color)
    }
    pub fn stroke(&mut self, path: &Path, width: f64, color: Rgba) {
        self.add(&path.offset(width * 0.5, false), 0.);
        self.add(&path.offset(-width * 0.5, true), 0.);
        self.paint(color)
    }
}

#[cfg(test)]
mod tests {
    use super::{Path, Point as P, Surface};

    #[test]
    fn signed_areas_preserve_subpixels_and_clipping() {
        let mut triangle = Path::start(P(-1., 0.));
        triangle.line(P(3., 0.));
        triangle.line(P(-1., 4.));
        triangle.line(P(-1., 0.));
        let mut canvas = Surface::new(3, 4, 1.);
        canvas.clip(0., 0., 2., 4.);
        canvas.fill(&triangle, 0., [250, 0, 0, 128]);
        assert_eq!(canvas.pixels[0], [125, 0, 0, 128]);
        assert_eq!(canvas.pixels[2], [0; 4]);
        assert_eq!(canvas.pixels[4], [63, 0, 0, 64]);
        assert_eq!(canvas.pixels[9], [0; 4]);
    }

    #[test]
    fn stroke_is_hollow_and_respects_fractional_scaling() {
        let mut frame = Path::start(P(2., 2.));
        for p in [P(8., 2.), P(8., 8.), P(2., 8.), P(2., 2.)] {
            frame.line(p);
        }
        let mut canvas = Surface::new(13, 13, 1.25);
        canvas.stroke(&frame, 1., [255; 4]);
        assert_eq!(canvas.pixels[2 * 13 + 6], [255; 4]);
        assert_eq!(canvas.pixels[3 * 13 + 6], [32; 4]);
        assert_eq!(canvas.pixels[6 * 13 + 6], [0; 4]);
    }
}
