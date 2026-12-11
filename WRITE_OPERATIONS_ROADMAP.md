# Write Operations Roadmap

**Date:** 2026-12-11  
**Status:** 📋 Planning  
**Current State:** Read-only (clone, fetch, checkout)

## Overview

aiogit currently focuses on **reading** repositories via git's wire protocols. The next major phase would be **write operations** - allowing users to author history and push changes.

## Current Capabilities (Read-Only)

✅ **Implemented:**
- Clone (full, shallow, blobless)
- Fetch into existing repository
- Checkout commits
- List remote refs
- Parallel batch operations
- Pack parsing and delta resolution
- Authentication (env vars, gh CLI, keyring)

❌ **Not Implemented:**
- Commits
- Push
- Branch creation
- Tag creation
- Merge
- Object writing

## Write Operations Breakdown

### 1. Local Object Writing

**What's needed:**
- Create blob objects (file contents)
- Create tree objects (directory structure)
- Create commit objects (with parent, author, committer, message)
- Write objects to `.git/objects/` (loose or packed)
- Update the index (staging area)

**Complexity:** Medium  
**Protocol:** Local file operations  
**Dependencies:** Pack writing, object hashing

**Example:**
```python
from aiogit import commit

# Stage a file
await add(repo_dir, "README.md")

# Create a commit
await commit(
    repo_dir,
    message="Update README",
    author=("Name", "email@example.com")
)
```

### 2. Branch Operations

**What's needed:**
- Create local branches (`refs/heads/<name>`)
- Delete local branches
- List local branches
- Switch branches (checkout)
- Rename branches

**Complexity:** Low  
**Protocol:** Local ref file operations  
**Dependencies:** Object writing (for commits)

**Example:**
```python
from aiogit import branch

# Create a branch
await branch.create(repo_dir, "feature/new-feature")

# List branches
branches = await branch.list(repo_dir)

# Delete a branch
await branch.delete(repo_dir, "old-feature")
```

### 3. Remote Operations (Push)

**What's needed:**
- Implement `git-receive-pack` protocol (client side)
- Negotiate common ancestors
- Send pack files to server
- Handle server responses (refs updates, errors)
- Support force pushes
- Handle pre-receive hooks

**Complexity:** High  
**Protocol:** `git-receive-pack` over HTTP or SSH  
**Dependencies:** Object writing, authentication

**Example:**
```python
from aiogit import push

# Push to remote
await push(
    repo_dir,
    remote="origin",
    branch="main",
    force=False
)
```

### 4. Tag Operations

**What's needed:**
- Create lightweight tags (`refs/tags/<name>`)
- Create annotated tags (tag objects)
- Delete tags
- List tags
- Push tags to remote

**Complexity:** Low-Medium  
**Protocol:** Local ref operations + push  
**Dependencies:** Object writing (for annotated tags)

**Example:**
```python
from aiogit import tag

# Create lightweight tag
await tag.create(repo_dir, "v1.0.0", commit_oid)

# Create annotated tag
await tag.create_annotated(
    repo_dir,
    "v1.0.0",
    commit_oid,
    message="Release version 1.0.0",
    tagger=("Name", "email@example.com")
)
```

### 5. Merge Operations

**What's needed:**
- Three-way merge algorithm
- Conflict detection
- Conflict resolution
- Merge commit creation
- Fast-forward detection

**Complexity:** Very High  
**Protocol:** Local operations  
**Dependencies:** Object reading, object writing, tree traversal

**Example:**
```python
from aiogit import merge

# Merge a branch
result = await merge(
    repo_dir,
    source="feature",
    target="main",
    strategy="recursive"
)

if result.has_conflicts:
    # Handle conflicts
    for file in result.conflicted_files:
        print(f"Conflict in {file}")
```

### 6. Fork Operations (GitHub-Specific)

**What's needed:**
- GitHub API client
- Create fork via API
- Wait for fork to be ready
- Clone the forked repository

**Complexity:** Medium  
**Protocol:** GitHub REST/GraphQL API  
**Dependencies:** Authentication, HTTP client

**Example:**
```python
from aiogit import fork

# Fork a repository
fork_info = await fork(
    "https://github.com/original/repo.git",
    org="my-org"  # Optional: fork to organization
)

# Clone the fork
await clone(fork_info.clone_url, "./fork")
```

## Implementation Priority

### Phase 1: Local Operations (Recommended First)

**Rationale:** Foundation for all write operations, no server interaction needed.

1. **Object writing** (blobs, trees, commits)
2. **Index management** (staging area)
3. **Local branch operations**
4. **Local tag operations**

**Estimated effort:** 2-3 weeks  
**Testing:** Can test entirely locally  
**Value:** Enables local history authoring

### Phase 2: Push Operations

**Rationale:** Enables sharing work with others.

1. **`git-receive-pack` protocol** (client side)
2. **Pack negotiation**
3. **Push with ref updates**
4. **Force push support**
5. **Error handling** (pre-receive hooks, conflicts)

**Estimated effort:** 3-4 weeks  
**Testing:** Requires test server or GitHub  
**Value:** Enables collaboration

### Phase 3: Advanced Operations

**Rationale:** Nice-to-have features for completeness.

1. **Merge operations**
2. **Conflict resolution**
3. **Cherry-pick**
4. **Rebase**

**Estimated effort:** 4-6 weeks  
**Testing:** Complex merge scenarios  
**Value:** Full git functionality

### Phase 4: Platform Integration

**Rationale:** GitHub-specific features.

1. **Fork operations** (GitHub API)
2. **Pull request creation** (GitHub API)
3. **Repository management** (GitHub API)

**Estimated effort:** 2-3 weeks  
**Testing:** Requires GitHub token  
**Value:** Workflow automation

## Technical Challenges

### 1. `git-receive-pack` Protocol

The server-side protocol for accepting pushes is complex:

- **Negotiation:** Client and server must agree on common objects
- **Pack transfer:** Client sends pack, server acknowledges
- **Ref updates:** Server sends results (success or errors)
- **Error handling:** Pre-receive hooks, permission checks

**References:**
- Git documentation: `gitreceive.txt` (not RFC, but authoritative)
- Implementation: `builtin/receive-pack.c` in git source

### 2. Object Writing

Writing objects correctly requires:

- **Hash calculation:** SHA-1 or SHA-256
- **Compression:** zlib for loose objects
- **Pack format:** Complex binary format with deltas
- **Index format:** Binary index file

**References:**
- Git documentation: `gitformat.txt`
- Existing implementation: `pack.py` (already does reading)

### 3. Merge Algorithm

Three-way merge is non-trivial:

- **Ancestor finding:** Find common ancestor
- **Diff calculation:** Compare changes
- **Merge strategy:** Recursive, resolve, or octopus
- **Conflict detection:** Identify conflicting changes
- **Conflict resolution:** Manual or automatic

**References:**
- Git documentation: `mergemodule.txt`
- Algorithm: "A Formal Evaluator of Mergeability of Parallel Programs"

## Alternative Approaches

### Option 1: Pure Python Implementation

**Pros:**
- Full control
- No external dependencies
- Async throughout

**Cons:**
- Significant development effort
- Must match git's behavior exactly
- Hard to get right

### Option 2: Wrap git Subprocess

**Pros:**
- Leverages battle-tested git
- Faster to implement
- Guaranteed compatibility

**Cons:**
- Defeats aiogit's purpose (no subprocess)
- Less control
- Platform dependencies

### Option 3: Hybrid Approach

**Pros:**
- Use aiogit for reads (fast, async)
- Use git subprocess for writes (reliable)
- Best of both worlds

**Cons:**
- Two implementations to maintain
- Complexity of coordination

### Option 4: Use pygit2 or gitpython

**Pros:**
- Mature libraries
- Full git functionality
- Well-tested

**Cons:**
- External dependencies
- Not async (pygit2) or mixed (gitpython)
- Less control

## Recommendation

**Start with Phase 1 (Local Operations)** using a **pure Python implementation**:

1. Implement object writing (build on existing pack reading code)
2. Implement index management
3. Implement local branch and tag operations
4. Test thoroughly against real git repositories

**Then evaluate Phase 2 (Push)** based on:
- User demand
- Complexity vs. value
- Availability of `git-receive-pack` references

**Consider Option 3 (Hybrid)** if:
- Pure Python implementation proves too complex
- Users need write operations soon
- Reliability is more important than purity

## References

- **Git Documentation:**
  - `gitformat.txt` - Object formats
  - `gitreceive.txt` - Receive-pack protocol
  - `mergemodule.txt` - Merge algorithm
  - `gitcli.txt` - Command-line interface

- **Existing Implementations:**
  - `pack.py` - Pack reading (already in aiogit)
  - `git` source code - Reference implementation
  - `pygit2` - Python bindings to libgit2
  - `gitpython` - Pure Python git implementation

- **Related Projects:**
  - `aiossh` - SSH transport (future)
  - `dulwich` - Pure Python git implementation
  - `pygit2` - libgit2 bindings

## Next Steps

1. **Gather requirements:** What write operations do users need most?
2. **Prototype:** Implement basic object writing
3. **Test:** Verify against real git repositories
4. **Decide:** Pure Python vs. hybrid vs. external library
5. **Implement:** Based on decision and priorities

## Questions to Answer

1. **What's the priority?** Are write operations needed soon?
2. **What's the use case?** Local authoring? Collaboration? Automation?
3. **What's the timeline?** When are write operations needed?
4. **What's the risk tolerance?** Pure Python vs. proven libraries?
5. **What's the maintenance burden?** Can we maintain a pure Python implementation?

## Conclusion

Write operations are a **significant undertaking** but would make aiogit a complete git implementation. The recommended approach is to:

1. Start with **local operations** (object writing, branches, tags)
2. Evaluate **push operations** based on demand and complexity
3. Consider **hybrid approach** if pure Python proves too challenging
4. Gather **user requirements** before committing to implementation

The credential system we just built is **essential** for any write operations, so that work is already done! 🎉