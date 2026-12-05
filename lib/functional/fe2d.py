"""fe2d.py — the planar elastic body of the 2D backend: scikit-fem P2 triangles, plane stress or plane strain.

WHAT: `Solid` assembles the stiffness of a `planar.TriMesh`, clamps the nodes a predicate selects, factorises once and
  answers three questions: the flexibility matrix of a set of dofs (what a contact solver needs), the displacement
  under nodal loads, and the in-plane strain at the quadrature points.
UNITS: mm, MPa (= N/mm2), so loads are N per mm of thickness (the out-of-plane width is applied by the caller).
PLANE STRESS uses the in-plane modulus E (the softer, lower-bound reading: a wide arm that is free to contract);
  PLANE STRAIN uses E / (1 - nu^2) in bending (the stiffer, upper-bound reading: a wide arm that cannot).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy.sparse.linalg import splu

from functional.planar import TriMesh

PLANES = ("stress", "strain")


@dataclass(frozen=True)
class BoundaryNodes:
    """Every node on the boundary (corner and mid-edge nodes of the P2 mesh) with its two dofs."""

    xy: Any  # (k, 2) undeformed positions
    dofs: Any  # (k, 2) global dof indices of (ux, uy)


class Solid:
    def __init__(
        self,
        mesh: TriMesh,
        *,
        modulus_mpa: float,
        poisson: float,
        plane: str,
        clamp: Callable[[Any], Any],
    ) -> None:
        import skfem
        from skfem.models.elasticity import lame_parameters, linear_elasticity

        if plane not in PLANES:
            raise ValueError(f"plane must be one of {PLANES}, got {plane!r}")
        self.mesh = mesh
        self._skmesh = skfem.MeshTri(mesh.points.T.copy(), mesh.triangles.T.copy())
        self.basis = skfem.Basis(
            self._skmesh, skfem.ElementVector(skfem.ElementTriP2())
        )
        lam, mu = lame_parameters(modulus_mpa, poisson)
        if plane == "stress":
            lam = 2.0 * lam * mu / (lam + 2.0 * mu)
        stiffness = skfem.asm(linear_elasticity(lam, mu), self.basis).tocsc()
        locs = self.basis.doflocs.T  # (N, 2): the position each dof lives at
        fixed = np.asarray(clamp(locs), dtype=bool)
        self.n_dofs = int(stiffness.shape[0])
        self.free = np.flatnonzero(~fixed)
        self._free_index = -np.ones(self.n_dofs, dtype=np.int64)
        self._free_index[self.free] = np.arange(len(self.free))
        self._lu = splu(stiffness[self.free][:, self.free].tocsc())
        self._qp_xy = np.asarray(self.basis.global_coordinates()).reshape(2, -1).T

    def boundary_nodes(self) -> BoundaryNodes:
        facets = self._skmesh.boundary_facets()
        corners = np.unique(self._skmesh.facets[:, facets])
        corner_dofs = self.basis.nodal_dofs[:, corners].T  # (nc, 2)
        mid_dofs = self.basis.facet_dofs[:, facets].T  # (nf, 2)
        dofs = np.vstack([corner_dofs, mid_dofs])
        xy = self.basis.doflocs[:, dofs[:, 0]].T
        return BoundaryNodes(xy, dofs)

    def flexibility(self, dofs: Any) -> Any:
        """The matrix G with u[dofs] = G f[dofs] for loads applied at `dofs` only (clamped dofs give zero rows)."""
        dofs = np.asarray(dofs, dtype=np.int64)
        k = len(dofs)
        pos = self._free_index[dofs]
        rhs = np.zeros((len(self.free), k))
        live = pos >= 0
        rhs[pos[live], np.flatnonzero(live)] = 1.0
        sol = self._lu.solve(rhs)
        out = np.zeros((k, k))
        out[live, :] = sol[pos[live], :]
        return out

    def displacement(self, dofs: Any, loads: Any) -> Any:
        """The full displacement vector for nodal `loads` (N per mm) applied at `dofs`."""
        f = np.zeros(self.n_dofs)
        np.add.at(f, np.asarray(dofs, dtype=np.int64), np.asarray(loads, dtype=float))
        u = np.zeros(self.n_dofs)
        u[self.free] = self._lu.solve(f[self.free])
        return u

    def strain_field(self, u: Any) -> tuple[Any, Any]:
        """(points, strain): the largest absolute in-plane principal strain at every quadrature point of every element."""
        grad = np.asarray(self.basis.interpolate(u).grad)  # (2, 2, nel, nqp)
        exx, eyy = grad[0, 0], grad[1, 1]
        exy = 0.5 * (grad[0, 1] + grad[1, 0])
        eps = np.abs(0.5 * (exx + eyy)) + np.sqrt((0.5 * (exx - eyy)) ** 2 + exy**2)
        return self._qp_xy, eps.reshape(-1)
