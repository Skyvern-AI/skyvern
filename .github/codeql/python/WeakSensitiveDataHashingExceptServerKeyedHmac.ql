/**
 * @name Use of a broken or weak cryptographic hashing algorithm on sensitive data
 * @description Using broken or weak cryptographic hashing algorithms can compromise security.
 * @kind path-problem
 * @problem.severity warning
 * @security-severity 7.5
 * @precision high
 * @id py/weak-sensitive-data-hashing
 * @tags security
 *       external/cwe/cwe-327
 *       external/cwe/cwe-328
 *       external/cwe/cwe-916
 */

// Copy of Security/CWE-327/WeakSensitiveDataHashing.ql from codeql/python-queries 1.9.2 (CodeQL 2.27.7).
// The only change is serverKeyedHmacMessage. The rule id must stay the same, or dismissed alerts come back as new.
// When CodeQL is updated, compare with the original:
// https://github.com/github/codeql/commits/main/python/ql/src/Security/CWE-327/WeakSensitiveDataHashing.ql
import python
import semmle.python.security.dataflow.WeakSensitiveDataHashingQuery
import semmle.python.dataflow.new.DataFlow
import semmle.python.dataflow.new.TaintTracking
import semmle.python.ApiGraphs
import WeakSensitiveDataHashingFlow::PathGraph

API::CallNode hmacCall() {
  result = API::moduleImport("hmac").getMember(["new", "HMAC", "digest"]).getACall()
}

module ServerKeyConfig implements DataFlow::ConfigSig {
  predicate isSource(DataFlow::Node node) {
    node =
      API::moduleImport("skyvern")
          .getMember("config")
          .getMember("settings")
          .getMember("SECRET_KEY")
          .asSource()
  }

  predicate isSink(DataFlow::Node node) { node = hmacCall().getParameter(0, "key").asSink() }
}

module ServerKeyFlow = TaintTracking::Global<ServerKeyConfig>;

/** Holds if `node` is the message of an HMAC whose key comes from the server's `SECRET_KEY` setting. */
predicate serverKeyedHmacMessage(DataFlow::Node node) {
  exists(API::CallNode call |
    call = hmacCall() and
    ServerKeyFlow::flowTo(call.getParameter(0, "key").asSink()) and
    node = call.getParameter(1, "msg").asSink()
  )
}

from
  WeakSensitiveDataHashingFlow::PathNode source, WeakSensitiveDataHashingFlow::PathNode sink,
  string ending, string algorithmName, string classification
where
  not serverKeyedHmacMessage(sink.getNode()) and
  (
    normalHashFunctionFlowPath(source, sink) and
    algorithmName = sink.getNode().(NormalHashFunction::Sink).getAlgorithmName() and
    classification = source.getNode().(NormalHashFunction::Source).getClassification() and
    ending = "."
    or
    computationallyExpensiveHashFunctionFlowPath(source, sink) and
    algorithmName = sink.getNode().(ComputationallyExpensiveHashFunction::Sink).getAlgorithmName() and
    classification =
      source.getNode().(ComputationallyExpensiveHashFunction::Source).getClassification() and
    (
      sink.getNode().(ComputationallyExpensiveHashFunction::Sink).isComputationallyExpensive() and
      ending = "."
      or
      not sink.getNode().(ComputationallyExpensiveHashFunction::Sink).isComputationallyExpensive() and
      ending =
        " for " + classification +
          " hashing, since it is not a computationally expensive hash function."
    )
  )
select sink.getNode(), source, sink,
  "$@ is used in a hashing algorithm (" + algorithmName + ") that is insecure" + ending,
  source.getNode(), "Sensitive data (" + classification + ")"
