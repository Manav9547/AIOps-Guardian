// AIOps Guardian pipeline: checkout, lint, test (commit 14), build and push
// the app image tagged with the commit SHA (commit 15), started automatically
// by every push to main through a smee.io webhook (commit 16), and deployed to
// Minikube with helm, keeping the live HPA floor (commit 21).
//
// Every stage calls a make target, so any stage can be run by hand when
// debugging. Later commits add the remaining stages of the guide's pipeline:
//   Train model (48) · creds from Vault instead of Jenkins (25)
//   Blocked tag? (41) · Deploy guardian (39) · Smoke test (32)
//
// Needs (docs/setup-jenkins.md):
//   section 10: Jenkins credential id `dockerhub` (Docker Hub username + access token)
//   section 11: kubectl, helm and a Minikube kubeconfig for the jenkins user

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
                withCredentials([usernamePassword(credentialsId: 'dockerhub',
                                                  usernameVariable: 'DOCKER_USER',
                                                  passwordVariable: 'UNUSED')]) {
                    sh 'make images TAG=$TAG'
                }
            }
        }

        stage('Push images') {
            steps {
                // make push logs in with a throwaway DOCKER_CONFIG, so the token
                // is never left in the jenkins user's ~/.docker/config.json.
                withCredentials([usernamePassword(credentialsId: 'dockerhub',
                                                  usernameVariable: 'DOCKER_USER',
                                                  passwordVariable: 'DOCKERHUB_TOKEN')]) {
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
                withCredentials([usernamePassword(credentialsId: 'dockerhub',
                                                  usernameVariable: 'DOCKER_USER',
                                                  passwordVariable: 'UNUSED')]) {
                    sh 'make deploy-booking TAG=$TAG DEPLOY_BY=jenkins'
                }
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
