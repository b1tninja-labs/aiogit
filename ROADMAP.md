# aiogit Roadmap

## Current Status

- [x] Core async git operations
- [x] Parallel ls-remote
- [x] Shallow clones
- [x] Blobless clones
- [x] Repo inspection
- [x] Basic test suite

## Next Steps

### Phase 1: Core Library (Current)
- [x] Async git operations
- [x] Parallel batch operations
- [x] Basic tests
- [ ] Comprehensive test coverage
- [ ] Documentation and examples

### Phase 2: Advanced Features
- [ ] Partial clones with custom filters
- [ ] Commit graph inspection
- [ ] Pack file analysis
- [ ] Reference transaction tracking
- [ ] Git LFS support

### Phase 3: Integration
- [ ] Integration with repoark
- [ ] CLI interface
- [ ] Configuration system
- [ ] Plugin architecture

### Phase 4: Optimization
- [ ] Connection pooling
- [ ] Request batching
- [ ] Caching layer
- [ ] Performance benchmarks

## Ideas

- Native git protocol implementation (bypass git CLI entirely)
- Git daemon support
- Smart cloning strategies
- Incremental fetch optimization
- Repository state machine
- Conflict resolution helpers

## Notes

This project extracts the async git implementation from repoark into a standalone library.
It focuses on using git's native protocols efficiently rather than wrapping subprocess calls.