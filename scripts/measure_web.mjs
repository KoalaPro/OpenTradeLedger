// Use the same TypeScript parser as the production build, including TSX and memo wrappers.
import { createRequire } from 'node:module'
import { readFileSync } from 'node:fs'
import { posix } from 'node:path'

const ts = createRequire(new URL('../web/package.json', import.meta.url))('typescript')
const sizes = {}
const errors = []

function visitFile(file) {
  const source = ts.createSourceFile(file, readFileSync(file, 'utf8'), ts.ScriptTarget.Latest, true)
  const line = pos => source.getLineAndCharacterOfPosition(pos).line
  function visit(node) {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
      const clause = node.importClause
      const bindings = clause?.namedBindings
      const typesOnly = clause?.isTypeOnly || (!clause?.name && bindings && ts.isNamedImports(bindings)
        && bindings.elements.length && bindings.elements.every(element => element.isTypeOnly))
      const target = posix.join(posix.dirname(file), node.moduleSpecifier.text)
      if (!typesOnly && file.startsWith('web/src/lib/') && /^web\/src\/(components\/|pages\/|App\b)/.test(target)) {
        errors.push(file + ' imports UI code from ' + target)
      }
    }
    if (ts.isFunctionLike(node) && node.body) {
      let parent = node.parent
      while (ts.isCallExpression(parent) || ts.isParenthesizedExpression(parent)) parent = parent.parent
      const name = node.name?.getText(source) || parent.name?.getText(source) || '<callback>'
      const key = file + '::' + name
      sizes[key] = Math.max(sizes[key] || 0, line(node.end - 1) - line(node.getStart(source)) + 1)
    }
    ts.forEachChild(node, visit)
  }
  visit(source)
}

JSON.parse(readFileSync(0, 'utf8')).forEach(visitFile)
process.stdout.write(JSON.stringify({ sizes, errors }))
