# Emit paths assigned to Fortran namelist variables ending in _file.
# Strip ! comments only when they occur outside quoted strings.
function strip_fortran_comment(line,    i, c, quote, out) {
    quote = ""
    out = ""
    for (i = 1; i <= length(line); i++) {
        c = substr(line, i, 1)
        if (quote != "") {
            out = out c
            if (c == quote) {
                if (substr(line, i + 1, 1) == quote) {
                    out = out quote
                    i++
                } else {
                    quote = ""
                }
            }
        } else if (c == "!") {
            break
        } else {
            if (c == "\047" || c == "\"") quote = c
            out = out c
        }
    }
    return out
}

{
    line = strip_fortran_comment($0)
    eq = index(line, "=")
    if (eq == 0) next

    lhs = substr(line, 1, eq - 1)
    if (tolower(lhs) !~ /^[[:space:]]*[a-z][a-z0-9_]*_file([[:space:]]*\([^)]*\))?[[:space:]]*$/) next

    rhs = substr(line, eq + 1)
    for (i = 1; i <= length(rhs); i++) {
        quote = substr(rhs, i, 1)
        if (quote != "\047" && quote != "\"") continue

        value = ""
        closed = 0
        i++
        while (i <= length(rhs)) {
            c = substr(rhs, i, 1)
            if (c == quote) {
                if (substr(rhs, i + 1, 1) == quote) {
                    value = value quote
                    i += 2
                    continue
                }
                closed = 1
                break
            }
            value = value c
            i++
        }

        if (closed && value != "" && tolower(value) != "none") print value
        if (!closed) break
    }
}
