// AIOps Guardian pipeline: checkout, lint, test (commit 14), build and push
// the app image tagged with the commit SHA (commit 15), started automatically
// by every push to main through a smee.io webhook (commit 16), and deployed to
// Minikube with helm, keeping the live HPA floor (commit 21). Docker Hub
// credentials come from Vault through a read-only AppRole (commit 25). A k6
// smoke test checks the deployed app (commit 32). The guardian is built too and
// deployed as its own release; a commit that only changes the guardian deploys
// only the guardian (commit 39, ci/changed.sh). A commit whose image the
// guardian rolled back is refused before it is built again (commit 41). The
// guardian's classifier is trained on every build and gated on its
// cross-validated accuracy, and the model is baked into the guardian image
// (commit 48).
//
// Every stage calls a make target, so any stage can be run by hand when
// debugging.
//
// Needs (docs/setup-jenkins.md):
//   section 10: Jenkins credential id `vault-approle` (Vault AppRole role_id + secret_id;
//               the Docker Hub login itself is only in Vault: secret/jenkins/dockerhub)
//   section 11: kubectl, helm and a Minikube kubeconfig for the jenkins user
// macOS/Windows hosts also need `make vault-forward` running and the global
// environment variable VAULT_ADDR=http://127.0.0.1:8200 (Linux: found automatically).

pipeline {
    agent any

    options {
        skipDefaultCheckout()          // checkout is its own visible stage below
        timestamps()
        timeout(time: 20, unit: 'MINUTES')
        disableConcurrentBuilds()
        buildDiscarder(logRotator(numToKeepStr: '20'))
    }

    // Commit 16: GitHub push -> smee.io -> this Jenkins' /github-webhook/
    // (docs/setup-webhook.md). Registered on the job after its first build.
    // Fallback if smee.io is blocked: replace with  pollSCM('* * * * *')
    triggers {
        githubPush()
    }

    environment {
        // Each build gets its own compose project, so CI never shares (or deletes)
        // the dev stack's containers and database on the same machine.
        COMPOSE_PROJECT_NAME = "aiops-ci-${env.BUILD_NUMBER}"
        // Docker picks a free host port for CI Postgres: no clash with a dev one on 5432.
        POSTGRES_PORT = '0'
    }

    stages {
        stage('Checkout') {
            steps {
                script {
                    def scmVars = checkout scm
                    sh 'git log -1 --format="Building %h by %an: %s"'
                    // Image tag for this build: first 12 chars of the commit SHA,
                    // the same default `make` computes when run by hand.
                    env.TAG = sh(script: 'git rev-parse --short=12 HEAD', returnStdout: true).trim()
                    // Commit 39: which releases to deploy, from the files changed since
                    // the last successful build. A guardian-only change deploys the
                    // guardian only, so booking's aiops/deployed-at stamp stays put.
                    def base = scmVars.GIT_PREVIOUS_SUCCESSFUL_COMMIT ?: ''
                    def changed = sh(script: "ci/changed.sh '${base}'", returnStdout: true).trim()
                    def flags = changed.readLines().collectEntries { it.tokenize('=') }
                    env.DEPLOY_BOOKING = flags.booking
                    env.DEPLOY_GUARDIAN = flags.guardian
                }
                echo "Image tag: ${env.TAG}; deploy booking: ${env.DEPLOY_BOOKING}, guardian: ${env.DEPLOY_GUARDIAN}"
            }
        }

        stage('Lint') {
            steps {
                sh 'make lint'
            }
        }

        stage('Test') {
            steps {
                sh 'make test'
            }
        }

        stage('Train model') {
            steps {
                // Commit 48: random forest on ml/data, 4-fold cross-validation by
                // run (ml/train.py). Fails the build if the mean accuracy is below
                // MIN_ACCURACY (Makefile); otherwise writes guardian/model.joblib,
                // which "Build images" bakes into the guardian image.
                sh 'make train'
            }
            post {
                success {
                    archiveArtifacts artifacts: 'guardian/model.joblib', fingerprint: true
                }
            }
        }

        stage('Blocked tag?') {
            steps {
                // Commit 41: stop at once if the guardian rolled this commit's
                // image back (booking/blocked-versions, commit 40). Before build
                // and push, so a blocked build never overwrites `latest` either.
                sh 'make check-blocked TAG=$TAG'
            }
        }

        stage('Build images') {
            steps {
                // The Docker Hub user names the images (<user>/booking-api). It is
                // public, so it is kept in env.DOCKER_USER for the later stages.
                withCredentials([usernamePassword(credentialsId: 'vault-approle',
                                                  usernameVariable: 'VAULT_ROLE_ID',
                                                  passwordVariable: 'VAULT_SECRET_ID')]) {
                    script {
                        env.DOCKER_USER = sh(script: 'make --no-print-directory vault-dockerhub-user',
                                             returnStdout: true).trim()
                    }
                }
                echo "Docker Hub user (from Vault): ${env.DOCKER_USER}"
                sh 'make images TAG=$TAG'
            }
        }

        stage('Push images') {
            steps {
                // make push reads the token from Vault with the AppRole and logs in
                // with a throwaway DOCKER_CONFIG, so the token is never stored in
                // Jenkins or left in the jenkins user's ~/.docker/config.json.
                withCredentials([usernamePassword(credentialsId: 'vault-approle',
                                                  usernameVariable: 'VAULT_ROLE_ID',
                                                  passwordVariable: 'VAULT_SECRET_ID')]) {
                    sh 'make push TAG=$TAG'
                }
            }
        }

        stage('Deploy booking') {
            when { environment name: 'DEPLOY_BOOKING', value: 'true' }
            steps {
                // helm upgrade to the image just pushed, handing back the HPA's live
                // floor so a deploy never undoes the guardian, then GET /health:
                // anything but 200 fails the build. Needs cluster access for the
                // jenkins user (docs/setup-jenkins.md, section 11).
                sh 'make deploy-booking TAG=$TAG DEPLOY_BY=jenkins'
            }
        }

        stage('Deploy guardian') {
            when { environment name: 'DEPLOY_GUARDIAN', value: 'true' }
            steps {
                // Its own release in namespace guardian (helm/guardian); the booking
                // release is not touched. Pause and dry-run (guardian-control) keep
                // their live values. Fails unless the new pod logs a decision.
                sh 'make deploy-guardian TAG=$TAG'
            }
        }

        stage('Smoke test') {
            steps {
                // k6 (load/smoke.js) for 30 s against the booking-api NodePort: every
                // endpoint must answer and a single failed request fails the build.
                // Uses k6 from PATH, else the grafana/k6 image.
                sh 'make smoke'
            }
        }
    }

    post {
        always {
            // Remove this build's test Postgres and its volume (guarded to aiops-ci-* only).
            sh 'make ci-clean || true'
            // Drop untagged layers left by rebuilds; tagged images stay as build cache.
            sh 'docker image prune -f > /dev/null || true'
        }
        cleanup {
            cleanWs()
        }
    }
}
