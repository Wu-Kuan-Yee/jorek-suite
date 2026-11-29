# Extract or rewrite the adas_dir assignment in a JOREK namelist.
# Usage:
#   awk -v mode=extract -f jorek_suite_adas_dir.awk input.in
#   awk -v mode=rewrite -v replacement=./adas/ -f jorek_suite_adas_dir.awk input.in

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

function trim(value) {
    sub(/^[[:space:]]+/, "", value)
    sub(/[[:space:]]+$/, "", value)
    return value
}

function parse_quoted_value(rhs,    i, c, q) {
    quote_start = 0
    quote_end = 0
    quote_char = ""
    parsed_value = ""

    for (i = 1; i <= length(rhs); i++) {
        q = substr(rhs, i, 1)
        if (q != "\047" && q != "\"") continue

        quote_char = q
        quote_start = i
        i++
        while (i <= length(rhs)) {
            c = substr(rhs, i, 1)
            if (c == quote_char) {
                if (substr(rhs, i + 1, 1) == quote_char) {
                    parsed_value = parsed_value quote_char
                    i += 2
                    continue
                }
                quote_end = i
                return 1
            }
            parsed_value = parsed_value c
            i++
        }
        return 0
    }
    return 0
}

{
    lines[NR] = $0
    code = strip_fortran_comment($0)
    eq = index(code, "=")
    if (eq == 0) next

    lhs = substr(code, 1, eq - 1)
    if (tolower(lhs) !~ /^[[:space:]]*adas_dir[[:space:]]*$/) next

    count++
    rhs = substr(code, eq + 1)
    if (!parse_quoted_value(rhs)) {
        parse_error = "adas_dir must have a quoted character value"
        next
    }

    if (mode == "extract") {
        extracted = trim(parsed_value)
    } else if (mode == "rewrite") {
        if (replacement == "") {
            parse_error = "rewrite mode requires a non-empty replacement"
            next
        }
        lines[NR] = substr($0, 1, eq + quote_start) replacement quote_char substr($0, eq + quote_end + 1)
    } else {
        parse_error = "mode must be extract or rewrite"
    }
}

END {
    if (parse_error != "") {
        print "ERROR: " parse_error > "/dev/stderr"
        exit 2
    }
    if (count > 1) {
        print "ERROR: expected at most one adas_dir assignment, found " count > "/dev/stderr"
        exit 2
    }

    if (mode == "extract") {
        if (count == 1 && extracted != "none") print extracted
        exit 0
    }

    if (mode == "rewrite") {
        if (count != 1) {
            print "ERROR: expected exactly one adas_dir assignment to rewrite" > "/dev/stderr"
            exit 2
        }
        for (i = 1; i <= NR; i++) print lines[i]
        exit 0
    }

    print "ERROR: mode must be extract or rewrite" > "/dev/stderr"
    exit 2
}
