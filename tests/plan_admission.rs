//! Per-invocation admission ceilings for argv and named environment entries.

use visioncraft::plan::{MAX_INVOCATION_ARGS, MAX_INVOCATION_ENV_NAMES};
use visioncraft::{ContractError, Invocation};

fn invocation(args: usize, env: usize) -> Invocation {
    Invocation {
        program: "cargo".into(),
        args: vec!["--flag".to_string(); args],
        cwd: ".".into(),
        env: (0..env).map(|i| format!("VAR{i}")).collect(),
        timeout_ms: 60_000,
        max_output_bytes: 65_536,
    }
}

#[test]
fn argv_at_the_ceiling_is_admitted_and_one_more_is_refused() {
    let admitted = invocation(MAX_INVOCATION_ARGS, 1);
    assert_eq!(admitted.validate(), Ok(()));
    let refused = invocation(MAX_INVOCATION_ARGS + 1, 1);
    let expected = Err(ContractError::Invalid(
        "invocation argument count exceeds admission ceiling".into(),
    ));
    assert_eq!(refused.validate(), expected);
}

#[test]
fn environment_names_at_the_ceiling_is_admitted_and_one_more_is_refused() {
    let admitted = invocation(1, MAX_INVOCATION_ENV_NAMES);
    assert_eq!(admitted.validate(), Ok(()));
    let refused = invocation(1, MAX_INVOCATION_ENV_NAMES + 1);
    let expected = Err(ContractError::Invalid(
        "invocation environment-name count exceeds admission ceiling".into(),
    ));
    assert_eq!(refused.validate(), expected);
}
