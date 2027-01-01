"""Equality of two Julia values field by field, for tests.

A profile is compared by its data, its bus count and its share in service, arrays and numbers by
value (``isequal``: a NaN equals a NaN), structs and dictionaries entry by
entry.
"""

_MODULE = """
module TestDeepEqual
import ..ESFEX
same(a::ESFEX.UnitProfile, b::ESFEX.UnitProfile) =
    a.buses == b.buses && isequal(a.data, b.data) && isequal(a.share, b.share)
same(a::AbstractArray{<:Number}, b::AbstractArray{<:Number}) = typeof(a) == typeof(b) && isequal(a, b)
same(a::AbstractArray, b::AbstractArray) =
    typeof(a) == typeof(b) && size(a) == size(b) && all(same(a[i], b[i]) for i in eachindex(a))
same(a::AbstractDict, b::AbstractDict) =
    typeof(a) == typeof(b) && length(a) == length(b) && all(haskey(b, k) && same(v, b[k]) for (k, v) in a)
same(a::Tuple, b::Tuple) = length(a) == length(b) && all(same(x, y) for (x, y) in zip(a, b))
same(a::Union{Type, Function, Module}, b::Union{Type, Function, Module}) = a === b
function same(a, b)
    T = typeof(a)
    T == typeof(b) || return false
    (a isa Number || a isa AbstractString || !isstructtype(T) || fieldcount(T) == 0) && return isequal(a, b)
    return all(same(getfield(a, f), getfield(b, f)) for f in fieldnames(T))
end
end
"""


def deep_equal():
    """The Julia function ``same(a, b)``."""
    from esfex.bridge.julia_setup import get_esfex_module, get_julia

    get_esfex_module()
    jl = get_julia()
    if not jl.seval("isdefined(Main, :TestDeepEqual)"):
        jl.seval(_MODULE)
    return jl.seval("TestDeepEqual.same")
