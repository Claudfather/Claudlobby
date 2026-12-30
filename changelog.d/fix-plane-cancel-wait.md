### Fixed — A cancelled request can return while its worker is still waiting

Installations using the Plane extra now select the same AnyIO version as
managed installations. With AnyIO 4.17, a request cancelled before its work
began could keep waiting for the worker to finish.
