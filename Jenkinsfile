// Jenkins pipeline for all exporters of this repository (docs/jenkins.md):
//   1. Plan    which exporters this build handles and what will be done with them
//   2. Checks  no credentials in git; each exporter's tests in its own base image
//   3. Build   Docker image per exporter; pushed to a registry when one is configured (main only)
//   4. Deploy  docker compose on a server over SSH, when one is configured (main only)
//   5. Verify  the deployed containers become healthy, otherwise the build is UNSTABLE
//
// Which exporters a build handles, the EXPORTERS parameter:
//   changed  (default) exporters whose folder changed since the last successful build; all of them
//            on the first build or when this Jenkinsfile changed
//   all      every exporter (a folder with a Dockerfile)
//   a,b      the named exporters
// One job per exporter instead: name the job after the exporter's folder (for example
// cyprus-dams-exporter) and point it to this Jenkinsfile; it then handles only that exporter.
//
// Nothing site-specific is in git. A site sets these once as Jenkins environment variables
// (Manage Jenkins -> System -> Global properties, or on a folder or agent); all are optional:
//   EXPORTERS_AGENT_LABEL           agent with Docker (default: docker)
//   EXPORTERS_REGISTRY              where to push, e.g. registry.example.com:5000/exporters; unset = build only
//   EXPORTERS_REGISTRY_CREDENTIALS  id of a username/password credential for it, if it needs a login
//   EXPORTERS_PLATFORMS             e.g. linux/amd64,linux/arm64: multi-arch images via docker buildx
//   EXPORTERS_DEPLOY_HOST           server to deploy to; unset = no deploy
//   EXPORTERS_DEPLOY_USER           SSH user on it (needs docker)
//   EXPORTERS_SSH_CREDENTIALS       id of an "SSH Username with private key" credential for it
//   EXPORTERS_DEPLOY_DIR            parent directory of the exporters on it (default: /opt/exporters)
// Plugins: Pipeline, Git; SSH Agent for deploy; Credentials Binding for a registry login.

def cfg(String name, String fallback = '') {
    def value = env."${name}"
    return (value ? value.toString() : fallback).trim()
}

def isMain() { return !env.BRANCH_NAME || env.BRANCH_NAME == 'main' }
def registry() { return cfg('EXPORTERS_REGISTRY').replaceAll('/+$', '') }
def deployDir() { return cfg('EXPORTERS_DEPLOY_DIR', '/opt/exporters').replaceAll('/+$', '') }
def imageName(String exporter) { return registry() ? "${registry()}/${exporter}" : exporter }

// The same functions decide each stage's `when` and feed the plan.
def needPush() { return !exporters.isEmpty() && isMain() && params.PUSH != false && registry() as boolean }
def needDeploy() { return needPush() && params.DEPLOY != false && cfg('EXPORTERS_DEPLOY_HOST') as boolean }

def allExporters() {
    def out = sh(script: 'for f in */Dockerfile; do [ -f "$f" ] && dirname "$f"; done; true', returnStdout: true).trim()
    return out ? out.split('\n').collect { it.trim() } : []
}

def selectExporters() {
    def all = allExporters()
    // A job named after an exporter handles only that one (JOB_NAME is folder/job/branch).
    def jobPath = env.JOB_NAME.split('/') as List
    def own = all.find { jobPath.contains(it) }
    def candidates = own ? [own] : all
    def wanted = (params.EXPORTERS ?: 'changed').trim()
    if (wanted == 'all') {
        return candidates
    }
    if (wanted != 'changed') {
        def names = wanted.split(',').collect { it.trim() }.findAll { it }
        def unknown = names.findAll { !all.contains(it) }
        if (unknown) {
            error("Unknown exporters: ${unknown.join(', ')}. Available: ${all.join(', ')}")
        }
        return candidates.findAll { names.contains(it) }
    }
    def previous = env.GIT_PREVIOUS_SUCCESSFUL_COMMIT
    if (!previous || sh(script: "git cat-file -e ${previous}^{commit}", returnStatus: true) != 0) {
        return candidates  // first build, or history rewritten since
    }
    def changed = sh(script: "git diff --name-only ${previous} HEAD", returnStdout: true).trim().split('\n').findAll { it }
    if (changed.contains('Jenkinsfile')) {
        return candidates
    }
    return candidates.findAll { e -> changed.any { it.startsWith(e + '/') } }
}

def withRegistryLogin(Closure body) {
    def credentials = cfg('EXPORTERS_REGISTRY_CREDENTIALS')
    if (!credentials) {
        body()
        return
    }
    withCredentials([usernamePassword(credentialsId: credentials, usernameVariable: 'REG_USER', passwordVariable: 'REG_PASSWORD')]) {
        withEnv(["REG_HOST=${registry().split('/')[0]}"]) {
            sh 'echo "$REG_PASSWORD" | docker login -u "$REG_USER" --password-stdin "$REG_HOST"'
        }
        body()
    }
}

// Script variables (no def): visible in every script block and `when`.
exporters = []
deployed = []
version = ''

pipeline {
    agent { label "${env.EXPORTERS_AGENT_LABEL ?: 'docker'}" }

    options {
        timeout(time: 60, unit: 'MINUTES')
        disableConcurrentBuilds()
        buildDiscarder(logRotator(numToKeepStr: '25'))
    }

    parameters {
        string(name: 'EXPORTERS', defaultValue: 'changed', trim: true,
               description: 'changed: exporters whose folder changed since the last successful build; all; or names, comma-separated (for example cyprus-dams-exporter).')
        booleanParam(name: 'PUSH', defaultValue: true,
                      description: 'Push images to EXPORTERS_REGISTRY (main branch only; nothing to push to if it is not set).')
        booleanParam(name: 'DEPLOY', defaultValue: true,
                      description: 'Deploy to EXPORTERS_DEPLOY_HOST after the push (main branch only; no deploy if it is not set).')
    }

    stages {
        stage('1. Plan') {
            steps {
                script {
                    if (cfg('EXPORTERS_DEPLOY_HOST') && !(cfg('EXPORTERS_DEPLOY_USER') && cfg('EXPORTERS_SSH_CREDENTIALS'))) {
                        error('EXPORTERS_DEPLOY_HOST is set: also set EXPORTERS_DEPLOY_USER and EXPORTERS_SSH_CREDENTIALS')
                    }
                    if (cfg('EXPORTERS_DEPLOY_HOST') && !registry()) {
                        echo 'EXPORTERS_DEPLOY_HOST is set but EXPORTERS_REGISTRY is not: the server pulls images from the registry, so there is no deploy'
                    }
                    exporters = selectExporters()
                    version = sh(script: 'git rev-parse --short=12 HEAD', returnStdout: true).trim()
                    def platforms = cfg('EXPORTERS_PLATFORMS')
                    echo """BUILD PLAN #${env.BUILD_NUMBER}${isMain() ? '' : " (branch ${env.BRANCH_NAME}: tests and images only)"}
  Exporters: ${exporters ? exporters.join(', ') : 'none: nothing changed (EXPORTERS=all to build everything)'}
  Tests:     ${exporters ? 'yes' : '-'}
  Images:    ${exporters ? "tag ${version}" + (needPush() && platforms ? ", platforms ${platforms}" : '') : '-'}
  Push:      ${needPush() ? registry() : '-'}
  Deploy:    ${needDeploy() ? "${cfg('EXPORTERS_DEPLOY_USER')}@${cfg('EXPORTERS_DEPLOY_HOST')}:${deployDir()}" : '-'}"""
                    currentBuild.description = exporters ? exporters.join(', ') : 'nothing changed'
                }
            }
        }

        stage('2. Checks') {
            steps {
                // Settings and credentials are local files (.env, router.env, ...), only *.example in git.
                sh '''
                    leaked=$(git ls-files | grep -E '\\.env$' || true)
                    if [ -n "$leaked" ]; then
                        echo "Credentials or local settings are tracked by git, remove them: $leaked"
                        exit 1
                    fi
                '''
                script {
                    for (e in exporters) {
                        withEnv(["EXPORTER=${e}"]) {
                            // In the exporter's own base image: the Python version it really runs on.
                            sh '''
                                set -e
                                base=$(awk 'toupper($1) == "FROM" { print $2; exit }' "$EXPORTER/Dockerfile")
                                echo "$EXPORTER: tests in $base"
                                docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD/$EXPORTER:/app:ro" -w /app "$base" sh -c '
                                    if [ -f requirements.txt ]; then
                                        pip install -q --disable-pip-version-check --root-user-action=ignore -r requirements.txt
                                    fi
                                    python -m unittest discover -s tests'
                            '''
                        }
                    }
                }
            }
        }

        stage('3. Build') {
            when { expression { !exporters.isEmpty() } }
            steps {
                script {
                    def build = {
                        for (e in exporters) {
                            withEnv(["EXPORTER=${e}", "IMAGE=${imageName(e)}", "VERSION=${version}",
                                     "PUSH=${needPush()}", "PLATFORMS=${cfg('EXPORTERS_PLATFORMS')}"]) {
                                sh '''
                                    set -e
                                    if [ "$PUSH" = true ] && [ -n "$PLATFORMS" ]; then
                                        # Multi-arch needs a buildx builder with the docker-container driver
                                        # (and QEMU on the agent for foreign platforms, see docs/jenkins.md).
                                        docker buildx inspect exporters >/dev/null 2>&1 || \
                                            docker buildx create --name exporters --driver docker-container >/dev/null
                                        docker buildx build --builder exporters --platform "$PLATFORMS" \
                                            -t "$IMAGE:$VERSION" -t "$IMAGE:latest" --push "$EXPORTER"
                                    else
                                        docker build -t "$IMAGE:$VERSION" "$EXPORTER"
                                        if [ "$PUSH" = true ]; then
                                            docker tag "$IMAGE:$VERSION" "$IMAGE:latest"
                                            docker push "$IMAGE:$VERSION"
                                            docker push "$IMAGE:latest"
                                        fi
                                    fi
                                '''
                            }
                        }
                    }
                    if (needPush()) {
                        withRegistryLogin(build)
                    } else {
                        build()
                    }
                }
            }
        }

        stage('4. Deploy') {
            when { expression { needDeploy() } }
            steps {
                script {
                    sshagent([cfg('EXPORTERS_SSH_CREDENTIALS')]) {
                        for (e in exporters) {
                            withEnv(["EXPORTER=${e}", "IMAGE=${imageName(e)}:${version}",
                                     "TARGET=${cfg('EXPORTERS_DEPLOY_USER')}@${cfg('EXPORTERS_DEPLOY_HOST')}",
                                     "DIR=${deployDir()}/${e}"]) {
                                // One exporter's failure (say, its settings are not on the server yet) does
                                // not stop the others.
                                catchError(buildResult: 'FAILURE', stageResult: 'FAILURE', message: "${e}: deploy failed") {
                                    sh '''
                                        set -e
                                        SSH="ssh -o StrictHostKeyChecking=accept-new -o BatchMode=yes $TARGET"
                                        $SSH "mkdir -p '$DIR'"
                                        # Code, compose file and *.example templates; the server's own settings
                                        # and credentials (.env, *.env) are never sent or overwritten.
                                        tar -C "$EXPORTER" -cf - --exclude=tests --exclude=__pycache__ \
                                            --exclude=.env --exclude='*.env' . | $SSH "tar -C '$DIR' -xf -"
                                        missing=""
                                        for t in $(ls -A "$EXPORTER" | sed -n 's/\\.example$//p'); do
                                            $SSH "test -f '$DIR/$t'" || missing="$missing $t"
                                        done
                                        if [ -n "$missing" ]; then
                                            echo "On $TARGET, create in $DIR from the .example templates next to them:$missing"
                                            exit 1
                                        fi
                                        $SSH "cd '$DIR' && export IMAGE='$IMAGE' && docker compose pull && docker compose up -d --no-build --remove-orphans"
                                    '''
                                    deployed << e
                                }
                            }
                        }
                    }
                }
            }
        }

        stage('5. Verify') {
            when { expression { needDeploy() && !deployed.isEmpty() } }
            steps {
                script {
                    sshagent([cfg('EXPORTERS_SSH_CREDENTIALS')]) {
                        for (e in deployed) {
                            withEnv(["EXPORTER=${e}", "TARGET=${cfg('EXPORTERS_DEPLOY_USER')}@${cfg('EXPORTERS_DEPLOY_HOST')}"]) {
                                // The containers' own healthchecks: /health answers only after a successful poll.
                                catchError(buildResult: 'UNSTABLE', stageResult: 'UNSTABLE', message: "${e}: not healthy") {
                                    sh '''
                                        SSH="ssh -o StrictHostKeyChecking=accept-new -o BatchMode=yes $TARGET"
                                        for i in $(seq 1 30); do
                                            state=$($SSH "docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' '$EXPORTER'" 2>/dev/null || echo missing)
                                            echo "$EXPORTER: $state"
                                            case "$state" in
                                                healthy) exit 0 ;;
                                                unhealthy|exited|dead|missing) break ;;
                                            esac
                                            sleep 10
                                        done
                                        $SSH "docker logs --tail 30 '$EXPORTER'" || true
                                        exit 1
                                    '''
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    post {
        always {
            script {
                // The build's own tags; layers stay as cache, `latest` stays for the next build.
                for (e in exporters) {
                    sh "docker image rm '${imageName(e)}:${version}' >/dev/null 2>&1 || true"
                }
            }
        }
    }
}
