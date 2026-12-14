// AIOps Guardian pipeline: checkout, lint, test (commit 14), build and push
// the app image tagged with the commit SHA (commit 15), started automatically
// by every push to main through a smee.io webhook (commit 16), and deployed to
// Minikube with helm, keeping the live HPA floor (commit 21). Docker Hub
// credentials come from Vault through a read-only AppRole (commit 25). A k6
// smoke test checks the deployed app (commit 32).
//
// Every stage calls a make target, so any stage can be run by hand when
// debugging. Later commits add the remaining stages of the guide's pipeline:
//   Train model (48) · Blocked tag? (41) · Deploy guardian (39)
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
                checkout scm
                sh 'git log -1 --format="Building %h by %an: %s"'
                script {
                    // Image tag for this build: first 12 chars of the commit SHA,
                    // the same default `make` computes when run by hand.
                    env.TAG = sh(script: 'git rev-parse --short=12 HEAD', returnStdout: true).trim()
                }
                echo "Image tag: ${env.TAG}"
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
            steps {
                // helm upgrade to the image just pushed, handing back the HPA's live
                // floor so a deploy never undoes the guardian, then GET /health:
                // anything but 200 fails the build. Needs cluster access for the
                // jenkins user (docs/setup-jenkins.md, section 11).
                sh 'make deploy-booking TAG=$TAG DEPLOY_BY=jenkins'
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
