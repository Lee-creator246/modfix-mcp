//! Lossless 3DMigoto / XXMI INI Concrete Syntax Tree (CST) & derived AST.
//!
//! Guarantees byte-identical roundtrip (`render(parse(src)) == src`) while preserving:
//! - UTF-8 BOM and original CRLF/LF line endings
//! - Full-line `;` comments only (inline `;` is preserved as value content)
//! - Bracketed resource targets such as `Pool.t[0] = ref ps-t0` (never mistaken for `[Section]`)
//! - Raw `ShaderRegex.*.Pattern`, `.InsertDeclarations`, and `.Replace` blocks
//! - Duplicate keys, ordered command streams, and nested `if/elif/else/endif` depth tracking
//!
//! Designed to accept a native `tree-sitter-migoto` grammar backend (never compiled to WASM).

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum LineKind {
    Blank,
    Comment,
    SectionHeader,
    KeyValue,
    ControlFlow,
    RawShaderRegexLine,
    Unknown,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CstLine {
    pub line_no: usize,
    pub kind: LineKind,
    /// Exact verbatim line slice including original line ending.
    pub raw: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SectionSummary {
    pub name: String,
    pub start_line: usize,
    pub end_line: usize,
    pub is_raw_shader_regex: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IniDocument {
    pub has_utf8_bom: bool,
    pub lines: Vec<CstLine>,
    pub sections: Vec<SectionSummary>,
    pub namespaces: Vec<String>,
    pub unbalanced_if_depth: isize,
    pub syntax_quirks: Vec<String>,
}

fn is_raw_regex_section(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    lower.starts_with("shaderregex")
        && (lower.ends_with(".pattern")
            || lower.ends_with(".insertdeclarations")
            || lower.ends_with(".replace"))
}

fn parse_section_header(trimmed: &str) -> Option<String> {
    if trimmed.starts_with('[') && trimmed.ends_with(']') && !trimmed.contains('=') {
        let inner = trimmed[1..trimmed.len() - 1].trim();
        if !inner.is_empty() {
            return Some(inner.to_string());
        }
    }
    None
}

pub fn parse_lossless(source: &str) -> IniDocument {
    let (has_utf8_bom, body) = match source.strip_prefix('\u{feff}') {
        Some(rest) => (true, rest),
        None => (false, source),
    };

    let mut lines = Vec::new();
    let mut sections: Vec<SectionSummary> = Vec::new();
    let mut namespaces = Vec::new();
    let mut syntax_quirks = Vec::new();
    let mut in_raw_regex = false;
    let mut if_depth: isize = 0;

    for (idx, chunk) in body.split_inclusive('\n').enumerate() {
        let line_no = idx + 1;
        let trimmed = chunk.trim();

        let kind = if trimmed.is_empty() {
            LineKind::Blank
        } else if let Some(sec_name) = parse_section_header(trimmed) {
            if let Some(prev) = sections.last_mut() {
                prev.end_line = line_no.saturating_sub(1);
            }
            in_raw_regex = is_raw_regex_section(&sec_name);
            sections.push(SectionSummary {
                name: sec_name,
                start_line: line_no,
                end_line: line_no,
                is_raw_shader_regex: in_raw_regex,
            });
            LineKind::SectionHeader
        } else if in_raw_regex {
            LineKind::RawShaderRegexLine
        } else if trimmed.starts_with(';') {
            LineKind::Comment
        } else {
            let lower = trimmed.to_ascii_lowercase();
            if lower.starts_with("if ") || lower == "if" {
                if_depth += 1;
                LineKind::ControlFlow
            } else if lower.starts_with("elif ") || lower.starts_with("else") {
                LineKind::ControlFlow
            } else if lower.starts_with("endif") {
                if_depth -= 1;
                LineKind::ControlFlow
            } else if let Some((lhs, rhs)) = trimmed.split_once('=') {
                let lhs_t = lhs.trim();
                let rhs_t = rhs.trim();
                if lhs_t.eq_ignore_ascii_case("namespace") {
                    namespaces.push(rhs_t.to_string());
                }
                if lhs_t.contains('[') && lhs_t.contains(']') {
                    syntax_quirks.push(format!("line {line_no}: bracketed_lhs ({lhs_t})"));
                }
                if rhs_t.starts_with('.') && rhs_t.len() > 1 && rhs_t.as_bytes()[1].is_ascii_digit() {
                    syntax_quirks.push(format!("line {line_no}: leading_dot_float ({rhs_t})"));
                }
                LineKind::KeyValue
            } else {
                LineKind::Unknown
            }
        };

        lines.push(CstLine {
            line_no,
            kind,
            raw: chunk.to_string(),
        });
    }

    if let Some(last) = sections.last_mut() {
        last.end_line = lines.len();
    }

    IniDocument {
        has_utf8_bom,
        lines,
        sections,
        namespaces,
        unbalanced_if_depth: if_depth,
        syntax_quirks,
    }
}

pub fn render_lossless(doc: &IniDocument) -> String {
    let mut out = String::new();
    if doc.has_utf8_bom {
        out.push('\u{feff}');
    }
    for line in &doc.lines {
        out.push_str(&line.raw);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserves_bom_crlf_brackets_inline_semicolon_and_regex() {
        let src = "\u{feff}namespace = Test\\Mod\r\n[TextureOverrideBody]\r\nPool.t[0] = ref ps-t0\r\n$x = .125 ; inline_semi\r\nif $active == 1\r\n  drawindexed = auto\r\nendif\r\n[ShaderRegexGlow.Pattern]\r\nmul r0.xyz, r0.xyz, cb0[1].xyz\r\n";
        let doc = parse_lossless(src);
        assert_eq!(render_lossless(&doc), src);
        assert_eq!(doc.unbalanced_if_depth, 0);
        assert_eq!(doc.sections.len(), 2);
        assert!(doc.sections[1].is_raw_shader_regex);
    }
}
